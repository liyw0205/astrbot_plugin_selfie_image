"""Image generation provider adapters."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import time
from io import BytesIO
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger

from .models import ImageModelTarget, normalize_nai_size
from .media_memory import media_to_thread
from .nai_seed import normalize_nai_seed, random_nai_seed
from .constants import MAX_GENERATED_IMAGE_BYTES, MAX_GENERATED_RESPONSE_BYTES, NAI_DEFAULT_SIZE
from .provider_parser import (
    add_html_image_candidate,
    add_maybe_image_url,
    add_srcset_image_urls,
    b64_to_bytes,
    build_model_list_urls,
    build_openai_chat_completions_endpoint,
    clean_image_url,
    collect_images_from_unknown,
    extract_image_urls_from_text,
    extract_model_ids_from_response,
    extract_openai_images_data,
    fetch_generated_image_url,
    http_error_preview,
    images_from_response_unknown,
    looks_like_binary_image,
    looks_like_relative_image_url,
    parse_image_response_body,
    normalize_gemini_base_url,
    normalize_image_base_url,
    provider_type_from_channel_payload,
    response_preview,
    resolve_response_url,
)
from .utils import bytes_to_data_url, normalize_aspect_ratio_value, normalize_image_aspect_value, normalize_image_resolution_value, normalize_image_mime
from .proxy import image_client_timeout
from .error_classify import format_timeout_user_message
from .gif_animation import (
    GIF_FRAME_DURATION_MS, NATIVE_GIF_FRAMES, compose_gif, gif_frames_from_prompt,
    gif_request_prompt, has_animated_gif, normalize_gif_frames,
)


@dataclass
class ImageReference:
    data: bytes
    mime_type: str = "image/png"
    source_url: str = ""
    is_action_template: bool = False


@dataclass
class ImageGenerateRequest:
    prompt: str
    aspect_ratio: str = "9:16"
    resolution: str = "1K"
    images: List[ImageReference] = field(default_factory=list)
    allow_compat_retry: bool = True
    max_image_bytes: int = MAX_GENERATED_IMAGE_BYTES
    reference_fidelity: str = ""
    img2img_strength: Optional[float] = None
    negative_prompt: str = ""
    output_format: str = ""
    frame_count: int = 0
    nai_size: str = NAI_DEFAULT_SIZE
    nai_character_prompts: List[Dict[str, str]] = field(default_factory=list)
    seed: Optional[int] = None


@dataclass
class ImageGenerateResult:
    images: List[bytes] = field(default_factory=list)
    source_media: List[Dict[str, str]] = field(default_factory=list)
    error: str = ""
    used_model: str = ""
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    retry_count: int = 0
    retry_exhausted: bool = False
    # Number of input reference images removed because the upstream echoed them
    # as generated outputs.  Kept for task diagnostics; not a provider error by
    # itself when other generated images are present.
    reference_echo_count: int = 0
    stage_timings: Dict[str, float] = field(default_factory=dict)


class BaseImageAdapter:
    """Common transport helpers for image providers.

    This class is intentionally a non-instantiable-by-contract adapter base:
    it owns request/response plumbing, while ``generate`` is implemented by
    each provider family (or inherited by a concrete compatibility adapter).
    Keeping the explicit runtime error preserves helper usage in lightweight
    integrations while making accidental production construction diagnosable.
    """

    is_adapter_contract = True

    def __init__(
        self,
        target: ImageModelTarget,
        session: aiohttp.ClientSession,
        download_session: Optional[aiohttp.ClientSession] = None,
    ):
        self.target = target
        self.session = session
        # Result URLs may use a model-specific proxy. Keep that transport
        # isolated from the generation session so SOCKS and HTTP routing do
        # not get mixed on one aiohttp connector.
        self.download_session = download_session if download_session is not None else session

    def build_json_headers(self, headers: Optional[Dict[str, str]] = None, *, bearer_auth: bool = True) -> Dict[str, str]:
        request_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "keep-alive",
            "User-Agent": "AI-Cat/1.0",
        }
        if bearer_auth and self.target.api_key:
            request_headers["Authorization"] = f"Bearer {self.target.api_key}"
        if headers:
            request_headers.update(headers)
        return request_headers

    async def post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
        *,
        bearer_auth: bool = True,
    ) -> aiohttp.ClientResponse:
        return await self.session.post(
            url,
            json=payload,
            headers=self.build_json_headers(headers, bearer_auth=bearer_auth),
            timeout=image_client_timeout(self.target.timeout),
            proxy=str(self.target.proxy or "").strip() or None,
        )

    async def _read_response_bytes(self, response: aiohttp.ClientResponse, max_bytes: int) -> tuple[Optional[bytes], str]:
        """Read a response in bounded chunks when aiohttp exposes a stream."""
        content = getattr(response, "content", None)
        iter_chunked = getattr(content, "iter_chunked", None)
        if callable(iter_chunked):
            total = 0
            with BytesIO() as buffer:
                async for chunk in iter_chunked(64 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        return None, f"上游响应超过 {max_bytes} bytes"
                    buffer.write(chunk)
                return buffer.getvalue(), ""
        try:
            raw = await response.read()
        except Exception as exc:
            msg = str(exc).strip() or type(exc).__name__
            return None, f"上游响应未完整接收: {msg}"
        if len(raw) > max_bytes:
            return None, f"上游响应超过 {max_bytes} bytes"
        return raw, ""

    async def response_json_or_error(
        self,
        response: aiohttp.ClientResponse,
        *,
        http_preview_limit: int = 500,
        invalid_json_preview_limit: int = 300,
    ) -> tuple[Optional[Any], str]:
        max_response_bytes = max(1024, int(self.target.extra.get("max_response_bytes") or MAX_GENERATED_RESPONSE_BYTES))
        content_length = response.headers.get("content-length", "")
        try:
            if content_length and int(content_length) > max_response_bytes:
                return None, f"上游响应超过 {max_response_bytes} bytes"
        except (TypeError, ValueError):
            pass
        try:
            raw, read_error = await self._read_response_bytes(response, max_response_bytes)
        except Exception as exc:
            msg = str(exc).strip() or type(exc).__name__
            return None, f"上游响应未完整接收: {msg}"
        if read_error:
            return None, read_error
        if raw is None:
            return None, "上游响应未完整接收"
        charset = response.charset or "utf-8"
        status = response.status

        def _decode_and_parse(blob: bytes) -> tuple[Optional[Any], str]:
            parsed, kind = parse_image_response_body(blob, charset)
            if status >= 400:
                if isinstance(parsed, (bytes, bytearray)):
                    preview_text = response_preview(bytes(parsed), http_preview_limit)
                else:
                    preview_text = parsed if isinstance(parsed, str) else blob.decode(charset, errors="replace")
                return None, f"HTTP {status}: {http_error_preview(str(preview_text), http_preview_limit)}"
            if kind == "empty":
                return None, f"接口返回非 JSON 内容: {response_preview('', invalid_json_preview_limit)}"
            if kind == "non-json":
                try:
                    text = blob.decode(charset, errors="replace")
                except Exception:
                    text = blob.decode("utf-8", errors="replace")
                return None, f"接口返回非 JSON 内容: {response_preview(text, invalid_json_preview_limit)}"
            return parsed, ""

        return await media_to_thread(_decode_and_parse, raw)

    async def post_json_data_or_error(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
        *,
        bearer_auth: bool = True,
        http_preview_limit: int = 500,
        invalid_json_preview_limit: int = 300,
    ) -> tuple[Optional[Any], str]:
        async with await self.post_json(url, payload, headers=headers, bearer_auth=bearer_auth) as response:
            return await self.response_json_or_error(
                response,
                http_preview_limit=http_preview_limit,
                invalid_json_preview_limit=invalid_json_preview_limit,
            )

    async def result_from_response(
        self,
        data: Any,
        req: ImageGenerateRequest,
        base_url: str,
        *,
        provider_name: str = "",
        detailed_error: bool = False,
    ) -> ImageGenerateResult:
        download_proxy = str((self.target.extra or {}).get("download_proxy") or "").strip() or str(self.target.proxy or "").strip()
        download_diagnostics: List[str] = []
        stage_timings: Dict[str, float] = {}
        parse_started = time.monotonic()
        collected = await asyncio.to_thread(collect_images_from_unknown, data)
        source_media = image_sources_from_response(data, base_url, collected=collected)
        stage_timings["provider_response_parse"] = round(
            max(0.0, min(86400.0, time.monotonic() - parse_started)), 3
        )
        images = await images_from_response_unknown(
            self.download_session,
            data,
            self.target.timeout,
            req.max_image_bytes,
            download_proxy,
            base_url,
            download_diagnostics,
            collected=collected,
            stage_timings=stage_timings,
        )
        if images:
            return ImageGenerateResult(
                images=images,
                source_media=source_media,
                stage_timings=stage_timings,
            )
        prefix = f"{provider_name} " if provider_name else ""
        if collected["urls"]:
            detail = "；原因: " + "；".join(download_diagnostics[:3]) if download_diagnostics else ""
            logger.warning(
                "[SelfieImage] generated image URL download failed: %s",
                "; ".join(download_diagnostics[:3]) or f"{len(collected['urls'])} URL(s)",
            )
            if not detailed_error or collected["b64"]:
                return ImageGenerateResult(
                    error=f"{prefix}接口返回了图片链接但下载失败。链接数: {len(collected['urls'])}{detail}",
                    stage_timings=stage_timings,
                )
            preview = await asyncio.to_thread(response_preview, data)
            return ImageGenerateResult(
                error=f"{prefix}接口返回了图片链接但下载失败。链接数: {len(collected['urls'])}{detail}；返回预览: {preview}",
                stage_timings=stage_timings,
            )
        if collected["b64"]:
            detail = "；".join(download_diagnostics[:3]) or "未取得有效图片数据"
            logger.warning("[SelfieImage] generated inline image processing failed: %s", detail)
            return ImageGenerateResult(
                error=f"{prefix}接口返回的 Base64 图片处理失败。数量: {len(collected['b64'])}；原因: {detail}",
                stage_timings=stage_timings,
            )
        if not detailed_error:
            return ImageGenerateResult(error="未生成任何图片", stage_timings=stage_timings)
        preview = await asyncio.to_thread(response_preview, data)
        return ImageGenerateResult(
            error=f"{prefix}未识别到可下载图片字段。返回预览: {preview}",
            stage_timings=stage_timings,
        )

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        """Generate an image; concrete adapters must override this method."""
        raise NotImplementedError(
            "BaseImageAdapter.generate() is an adapter contract; use create_adapter() "
            "to obtain a concrete provider implementation"
        )


def image_sources_from_response(
    data: Any,
    base_url: str = "",
    *,
    collected: Optional[Dict[str, List[str]]] = None,
) -> List[Dict[str, str]]:
    """Keep the upstream URL/base64 source after the adapter downloads image bytes."""
    if not isinstance(collected, dict):
        collected = collect_images_from_unknown(data)
    sources: List[Dict[str, str]] = []
    seen = set()
    for value in collected.get("b64") or []:
        source = str(value or "").strip()
        if not source or source in seen:
            continue
        seen.add(source)
        sources.append({"type": "base64", "value": source})
    # Match the downloader's order for URL-backed images.
    for value in [*(collected.get("urls") or []), *(collected.get("others") or [])]:
        source = resolve_response_url(str(value or ""), base_url) if base_url else str(value or "").strip()
        if not source or not source.lower().startswith(("http://", "https://")) or source in seen:
            continue
        seen.add(source)
        sources.append({"type": "url", "value": source})
    return sources


def _is_automatic_aspect(aspect: str) -> bool:
    return normalize_image_aspect_value(aspect) in {"", "自动"}


def resolve_image_resolution(resolution: str, model: str = "") -> str:
    """Resolve automatic quality against the actual model for this attempt."""
    value = normalize_image_resolution_value(resolution)
    if value not in {"", "自动"}:
        return value
    match = re.search(r"(?<![a-z0-9])([1248])k\Z", str(model or "").strip(), re.I)
    return f"{match.group(1)}K" if match else "1K"


def _aspect_orientation(aspect: str) -> str:
    """Classify both preset and free-form ratios without losing orientation."""
    ratio = normalize_aspect_ratio_value(aspect)
    if ratio:
        width, height = map(int, ratio.split(":"))
        if width == height:
            return "square"
        return "portrait" if width < height else "landscape"
    return "portrait" if _is_automatic_aspect(aspect) else "square"


def map_aspect_ratio_to_openai_size(aspect: str) -> str:
    orientation = _aspect_orientation(aspect)
    if orientation == "square":
        return "1024x1024"
    if orientation == "landscape":
        return "1792x1024"
    return "1024x1792"


def _fit_canvas(aspect: str, max_edge: int, step: int) -> tuple[int, int]:
    """Fit a reduced ratio to the pixel grid without sacrificing the size tier."""
    width, height = map(int, aspect.split(":"))
    longest = max(width, height)
    multiple = (max_edge // (step * longest)) * step
    if multiple and max_edge - multiple * longest <= min(step * 3, max_edge // 6):
        return width * multiple, height * multiple
    # Coprime photo dimensions may not fit exactly on the provider's grid.
    units = max_edge // step
    scaled_width = max(1, round(units * width / longest)) * step
    scaled_height = max(1, round(units * height / longest)) * step
    return scaled_width, scaled_height


def map_aspect_ratio_to_gpt_image_size(
    aspect: str, resolution: str = "1K", *, fixed_sizes: bool = False,
) -> str:
    """Map the requested GPT Image canvas and tier to width x height."""
    orientation = _aspect_orientation(aspect)
    scale = {"2K": 2, "4K": 4, "8K": 8}.get(str(resolution or "").strip().upper(), 1)
    if orientation == "square":
        width, height = 1024, 1024
    elif orientation == "landscape":
        width, height = 1536, 1024
    else:
        width, height = 1024, 1536
    ratio = normalize_aspect_ratio_value(aspect)
    if ratio and not fixed_sizes:
        width, height = _fit_canvas(ratio, max(width, height) * scale, 16)
        return f"{width}x{height}"
    return f"{width * scale}x{height * scale}"


def map_aspect_ratio_to_agnes_size(aspect: str) -> str:
    ratio = normalize_aspect_ratio_value(aspect) or ("9:16" if _is_automatic_aspect(aspect) else "1:1")
    if ratio == "3:2":
        return "1024x682"
    if ratio == "2:3":
        return "682x1024"
    width, height = map(int, ratio.split(":"))
    longest = max(width, height)
    width, height = max(1, round(1024 * width / longest)), max(1, round(1024 * height / longest))
    return f"{width}x{height}"


def _agnes_image_family(model: str) -> str:
    """Select the image request schema from the Agnes model id.

    Agnes Image 2.0 accepts exact pixel sizes, while 2.1/2.5 use resolution
    tiers and an optional ``ratio`` field.  Model ids are intentionally the
    source of truth because one channel may expose multiple Agnes versions.
    """
    normalized = str(model or "").strip().lower().replace("_", "-")
    if re.search(r"agnes-image-(?:v?2\.0|20)(?:-|$)", normalized):
        return "v20"
    return "v21"


def _agnes_image_resolution(value: str) -> str:
    text = str(value or "").strip().upper()
    if text in {"1K", "2K", "3K", "4K"}:
        return text
    # Agnes Image 2.1/2.5 accept resolution tiers rather than exact pixels.
    # Legacy pixel-size values therefore fall back to the smallest tier.
    return "1K"


def is_gpt_image_model(model: str) -> bool:
    return "gpt-image" in str(model or "").lower()


def _has_animated_gif(images: List[bytes]) -> bool:
    return has_animated_gif(images)


def _gif_frames(req: ImageGenerateRequest) -> int:
    return normalize_gif_frames(req.frame_count) if req.frame_count else gif_frames_from_prompt(req.prompt)


def _image_request_prompt(req: ImageGenerateRequest) -> str:
    return gif_request_prompt(req.prompt, _gif_frames(req)) if req.output_format == "gif" else req.prompt


def _gif_payload_options(req: ImageGenerateRequest) -> Dict[str, int]:
    if req.output_format != "gif":
        return {}
    options = {"frame_duration_ms": GIF_FRAME_DURATION_MS}
    frames = _gif_frames(req)
    # Avoid large native frame counts; request a prompt-driven storyboard fallback.
    if frames <= NATIVE_GIF_FRAMES:
        options["frame_count"] = frames
    return options


def _gpt_request_size(req: ImageGenerateRequest, model: str, resolution: str) -> str:
    if _is_automatic_aspect(req.aspect_ratio):
        return "auto"
    fixed_sizes = str(model).lower() in {"gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5"}
    return map_aspect_ratio_to_gpt_image_size(req.aspect_ratio, resolution, fixed_sizes=fixed_sizes)


def _prompt_with_canvas(req: ImageGenerateRequest) -> str:
    ratio = normalize_aspect_ratio_value(req.aspect_ratio)
    prompt = _image_request_prompt(req)
    return f"{prompt}\n\nOutput canvas aspect ratio: {ratio}." if ratio else prompt


def _looks_like_url_only_error(error: Any) -> bool:
    text = str(error or "")
    return bool(
        re.search(
            r"(?:only\s+supports?|supports?\s+only|仅支持)\s*[`\"']*response_format[`\"']*\s*[:=]\s*[`\"']*url\b",
            text,
            flags=re.I,
        )
    )


def _gpt_image_payload_profiles(req: ImageGenerateRequest, model: str) -> List[Dict[str, Any]]:
    """Build one or two OpenAI Images payloads (standard then flexible).

    Source: starmiaoa/astrbot-plugin-gpt-image dual-profile idea (target 10).
    - standard: explicit pixel size (official / many NewAPI relays)
    - flexible: omit size for tier-aware gateways that reject pixel dimensions

    Args:
        req: Image request with the requested resolution and orientation.
        model: Actual model identifier for automatic resolution selection.

    Returns:
        Ordered request payloads that preserve the requested resolution tier.
    """
    base_model = model or "gpt-image-1"
    resolution = resolve_image_resolution(req.resolution, model)
    size = _gpt_request_size(req, base_model, resolution)
    standard: Dict[str, Any] = {
        "model": base_model,
        "prompt": _image_request_prompt(req),
        "n": 1,
        "size": size,
    }
    if req.output_format:
        standard["output_format"] = req.output_format
    standard.update(_gif_payload_options(req))
    if resolution in {"2K", "4K", "8K"} or (
        resolution == "1K" and resolve_image_resolution("自动", model) != "1K"
    ):
        # OpenAI-compatible gateways may expose larger tiers as an extension;
        # keep the standard 1K profile compatible with the official API.
        standard["resolution"] = resolution.lower()
    profiles = [standard]
    if "resolution" in standard:
        # Keep the requested tier on retries instead of falling back to 1K.
        flexible = dict(standard)
        flexible.pop("size")
        flexible["prompt"] = _prompt_with_canvas(req)
        profiles.append(flexible)
    elif req.allow_compat_retry:
        alt = dict(standard)
        if size not in {"1024x1024", "1024x1536", "1536x1024"}:
            alt.pop("size")
            alt["prompt"] = _prompt_with_canvas(req)
        else:
            alt["response_format"] = "b64_json"
        if alt != standard:
            profiles.append(alt)
    return profiles


class OpenAIImageAdapter(BaseImageAdapter):
    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        if req.output_format and (
            req.output_format not in {"png", "jpeg", "webp", "gif"}
            or not is_gpt_image_model(self.target.model)
        ):
            return ImageGenerateResult(error="该模型或输出格式不支持，请使用 GPT Image 模型和 png、jpeg、webp、gif 格式")
        if req.images:
            if not is_gpt_image_model(self.target.model):
                return ImageGenerateResult(error="OpenAI 图生图仅支持 gpt-image 系列模型，DALL-E 系列不支持参考图")
            result = await self.generate_edit(req)
        else:
            result = await self.generate_image(req)
        if req.output_format == "gif" and not result.error:
            # Keep companion static images and their original source metadata.
            if not await asyncio.to_thread(_has_animated_gif, result.images):
                frames = _gif_frames(req)
                if frames > NATIVE_GIF_FRAMES:
                    started = time.monotonic()
                    try:
                        # An echoed reference is not a generated storyboard.
                        references = {ref.data for ref in req.images}
                        candidates = [image for image in result.images if image not in references]
                        animation = await asyncio.to_thread(compose_gif, candidates, frames, req.prompt, req.max_image_bytes)
                        result.images.insert(0, animation)
                        result.source_media.insert(0, {"type": "base64", "value": base64.b64encode(animation).decode("ascii")})
                    except (OSError, ValueError) as exc:
                        result.error = f"上游未返回多帧 GIF，本地合成失败：{exc}"
                    finally:
                        result.stage_timings["gif_composition"] = round(time.monotonic() - started, 3)
                else:
                    result.error = "已请求 GIF 动图，但上游未返回多帧 GIF；16 帧以内不进行本地合成"
                if result.error:
                    result.images = []
                    result.source_media = []
        return result

    def build_image_payload(self, req: ImageGenerateRequest, *, profile: str = "standard") -> Dict[str, Any]:
        gpt_image = is_gpt_image_model(self.target.model)
        if not gpt_image:
            payload: Dict[str, Any] = {
                "model": self.target.model or "dall-e-3",
                "prompt": req.prompt,
                "n": 1,
                "size": map_aspect_ratio_to_openai_size(req.aspect_ratio),
                "response_format": "b64_json",
            }
            return payload
        profiles = _gpt_image_payload_profiles(req, self.target.model or "gpt-image-1")
        if profile == "flexible" and len(profiles) > 1:
            return profiles[1]
        return profiles[0]

    def create_image_url(self) -> str:
        base = normalize_image_base_url(self.target.base_url) or "https://api.openai.com"
        return f"{base}/v1/images/generations"

    async def _result_from_openai_images_data(
        self,
        data: Any,
        req: ImageGenerateRequest,
        base: str,
    ) -> ImageGenerateResult:
        parse_started = time.monotonic()
        extract_timings: Dict[str, float] = {}
        images = await media_to_thread(
            extract_openai_images_data, data, req.max_image_bytes, extract_timings
        )
        extract_elapsed = round(max(0.0, min(86400.0, time.monotonic() - parse_started)), 3)
        if images:
            source_media = await asyncio.to_thread(image_sources_from_response, data, base)
            extract_timings["image_response_extract"] = extract_elapsed
            # A mixed response still needs to download its URL-backed outputs.
            if not any(source["type"] == "url" for source in source_media):
                return ImageGenerateResult(
                    images=images,
                    source_media=source_media,
                    stage_timings=extract_timings,
                )
        result = await self.result_from_response(data, req, base, detailed_error=True)
        for stage, elapsed in extract_timings.items():
            if stage == "image_base64_decode":
                result.stage_timings[stage] = round(
                    min(86400.0, result.stage_timings.get(stage, 0.0) + elapsed), 3
                )
        result.stage_timings["image_response_extract"] = extract_elapsed
        return result

    async def generate_image(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        from .error_classify import is_param_profile_switch_error

        base = normalize_image_base_url(self.target.base_url) or "https://api.openai.com"
        url = self.create_image_url()

        if is_gpt_image_model(self.target.model):
            profiles = _gpt_image_payload_profiles(req, self.target.model or "gpt-image-1")
        else:
            profiles = [self.build_image_payload(req)]

        last_error = ""
        # At most one create POST per profile; never loop the same billable body on timeout.
        for index, payload in enumerate(profiles):
            try:
                data, error = await self.post_json_data_or_error(url, payload)
            except asyncio.TimeoutError:
                return ImageGenerateResult(
                    error=format_timeout_user_message("local", self.target.timeout)
                )
            if error or data is None:
                last_error = error or "接口未返回有效 JSON"
                if req.allow_compat_retry and _looks_like_url_only_error(last_error):
                    url_payload = dict(payload)
                    url_payload["response_format"] = "url"
                    try:
                        url_data, url_error = await self.post_json_data_or_error(url, url_payload)
                    except asyncio.TimeoutError:
                        return ImageGenerateResult(
                            error=format_timeout_user_message("local", self.target.timeout)
                        )
                    if url_error or url_data is None:
                        return ImageGenerateResult(error=url_error or "接口未返回有效 JSON")
                    return await self._result_from_openai_images_data(url_data, req, base)
                # Switch profile only on parameter-class failures, and only once.
                if (
                    index == 0
                    and len(profiles) > 1
                    and req.allow_compat_retry
                    and is_param_profile_switch_error(last_error)
                ):
                    continue
                return ImageGenerateResult(error=last_error)
            return await self._result_from_openai_images_data(data, req, base)
        return ImageGenerateResult(error=last_error or "接口未返回有效 JSON")

    def _build_edit_form(
        self,
        req: ImageGenerateRequest,
        image_field_name: str,
        *,
        include_size: bool = True,
        include_input_fidelity: bool = True,
    ) -> aiohttp.FormData:
        form = aiohttp.FormData()
        form.add_field("model", self.target.model or "gpt-image-1")
        form.add_field("prompt", _image_request_prompt(req) if include_size else _prompt_with_canvas(req))
        form.add_field("n", "1")
        if req.output_format:
            form.add_field("output_format", req.output_format)
        for name, value in _gif_payload_options(req).items():
            form.add_field(name, str(value))
        resolution = resolve_image_resolution(req.resolution, self.target.model)
        if include_size:
            size = _gpt_request_size(req, self.target.model or "gpt-image-1", resolution)
            if size:
                form.add_field("size", size)
        if resolution in {"2K", "4K", "8K"} or (
            resolution == "1K" and resolve_image_resolution("自动", self.target.model) != "1K"
        ):
            form.add_field("resolution", resolution.lower())
        if include_input_fidelity and str(req.reference_fidelity or "").strip().lower() == "low":
            form.add_field("input_fidelity", "low")
        # Official GPT Image / many NewAPI relays expect repeated image[] parts (img_gen).
        # Some older relays only accept bare "image". Caller tries preferred name first.
        for index, image in enumerate(req.images):
            ext = "jpg" if "jpeg" in image.mime_type else "webp" if "webp" in image.mime_type else "gif" if "gif" in image.mime_type else "png"
            form.add_field(
                image_field_name,
                image.data,
                filename=f"image_{index}.{ext}",
                content_type=image.mime_type or "image/png",
            )
        return form

    async def _post_edit_form(
        self,
        url: str,
        req: ImageGenerateRequest,
        image_field_name: str,
        *,
        include_size: bool = True,
        include_input_fidelity: bool = True,
    ) -> tuple[Optional[Any], str]:
        headers = {
            "Accept": "application/json",
            "Connection": "keep-alive",
            "User-Agent": "AI-Cat/1.0",
        }
        if self.target.api_key:
            headers["Authorization"] = f"Bearer {self.target.api_key}"
        async with self.session.post(
            url,
            data=self._build_edit_form(
                req,
                image_field_name,
                include_size=include_size,
                include_input_fidelity=include_input_fidelity,
            ),
            headers=headers,
            timeout=image_client_timeout(self.target.timeout),
            proxy=str(self.target.proxy or "").strip() or None,
        ) as response:
            return await self.response_json_or_error(response)

    async def generate_edit(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        base = normalize_image_base_url(self.target.base_url) or "https://api.openai.com"
        url = f"{base}/v1/images/edits"
        # Profiles: field name + size omit. Cap attempts to avoid multi-bill spam.
        # Prefer sized image[] first: some relays (e.g. WisArt) often reset mid-body
        # on omit-size edits, while sized body completes more reliably.
        use_low_input_fidelity = str(req.reference_fidelity or "").strip().lower() == "low"
        if use_low_input_fidelity:
            profiles = (
                [
                    ("image[]", True, True),
                    ("image[]", True, False),
                    ("image", True, False),
                    ("image[]", False, False),
                ]
                if req.allow_compat_retry
                else [("image[]", True, True)]
            )
        elif req.allow_compat_retry:
            profiles = [
                ("image[]", True, False),
                ("image", True, False),
                ("image[]", False, False),
            ]
        else:
            profiles = [("image[]", True, False)]

        last_error = ""
        try:
            from .error_classify import is_param_profile_switch_error, is_transport_profile_switch_error

            for index, (field_name, include_size, include_input_fidelity) in enumerate(profiles):
                data, error = await self._post_edit_form(
                    url,
                    req,
                    field_name,
                    include_size=include_size,
                    include_input_fidelity=include_input_fidelity,
                )
                if not error and data is not None:
                    return await self._result_from_openai_images_data(data, req, base)
                last_error = error or "接口未返回有效 JSON"
                # Switch profile on param/schema issues or incomplete transfer resets.
                if index + 1 < len(profiles) and (
                    is_param_profile_switch_error(last_error)
                    or is_transport_profile_switch_error(last_error)
                    or "image" in str(last_error).lower()
                ):
                    continue
                break
            return ImageGenerateResult(error=last_error or "接口未返回有效 JSON")
        except asyncio.TimeoutError:
            return ImageGenerateResult(error=format_timeout_user_message("local", self.target.timeout))


class OpenAIChatImageAdapter(OpenAIImageAdapter):
    """GPT image relays that only expose chat/completions with images-style JSON."""

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        return await self.generate_image(req)

    def create_image_url(self) -> str:
        return build_openai_chat_completions_endpoint(self.target.base_url)


class GeminiImageAdapter(BaseImageAdapter):
    def build_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        parts: List[Dict[str, Any]] = [{"text": req.prompt}]
        for image in req.images:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": image.mime_type or "image/png",
                        "data": base64.b64encode(image.data).decode("utf-8"),
                    }
                }
            )
        config: Dict[str, Any] = {"responseModalities": ["IMAGE"]}
        ratio = normalize_aspect_ratio_value(req.aspect_ratio)
        if ratio == "7:3":
            ratio = "21:9"
        if ratio in {
            "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9",
        }:
            config["imageConfig"] = {"aspectRatio": ratio}
        return {"contents": [{"parts": parts}], "generationConfig": config}

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        base = normalize_gemini_base_url(self.target.base_url) or "https://generativelanguage.googleapis.com"
        model_path = self.target.model if self.target.model.startswith("models/") else f"models/{self.target.model}"
        url = f"{base}/v1beta/{model_path}:generateContent"
        headers = {
            "x-goog-api-key": self.target.api_key,
        }
        try:
            data, error = await self.post_json_data_or_error(url, self.build_payload(req), headers=headers, bearer_auth=False)
            if error or data is None:
                return ImageGenerateResult(error=error or "接口未返回有效 JSON")
        except asyncio.TimeoutError:
            return ImageGenerateResult(error=format_timeout_user_message("local", self.target.timeout))
        return await self.result_from_response(data, req, base)


class GeminiOpenAIImageAdapter(BaseImageAdapter):
    def build_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        content: List[Dict[str, Any]] = [{"type": "text", "text": f"Generate an image: {req.prompt}"}]
        for image in req.images:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": bytes_to_data_url(image.data, image.mime_type)},
                }
            )
        return {
            "model": self.target.model,
            "messages": [{"role": "user", "content": content}],
            "modalities": ["image", "text"],
            "stream": False,
        }

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        base = normalize_image_base_url(self.target.base_url)
        url = f"{base}/v1/chat/completions"
        data, error = await self.post_json_data_or_error(url, self.build_payload(req))
        if error or data is None:
            return ImageGenerateResult(error=error or "接口未返回有效 JSON")
        return await self.result_from_response(data, req, base, detailed_error=True)


class SimpleOpenAIImageAdapter(BaseImageAdapter):
    default_base_url = ""
    default_model = ""

    def build_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        return {
            "model": self.target.model or self.default_model,
            "prompt": req.prompt,
            "response_format": "b64_json",
        }

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        base = normalize_image_base_url(self.target.base_url) or self.default_base_url
        url = f"{base}/v1/images/generations"
        data, error = await self.post_json_data_or_error(url, self.build_payload(req), http_preview_limit=300)
        if error or data is None:
            return ImageGenerateResult(error=error or "接口未返回有效 JSON")
        return await self.result_from_response(data, req, base)


class ZImageAdapter(SimpleOpenAIImageAdapter):
    default_base_url = "https://ai.gitee.com"
    default_model = "z-image-turbo"

    def build_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        return {
            "model": self.target.model or self.default_model,
            "prompt": req.prompt,
            "size": map_aspect_ratio_to_openai_size(req.aspect_ratio),
            "num_inference_steps": 9,
        }


class JimengImageAdapter(SimpleOpenAIImageAdapter):
    default_base_url = "http://localhost:5100"
    default_model = "jimeng-4.5"


class GrokImageAdapter(SimpleOpenAIImageAdapter):
    default_base_url = "https://api.x.ai"
    default_model = "grok-imagine-image"

    def build_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.target.model or self.default_model,
            "prompt": req.prompt,
            "resolution": (req.resolution or "2K").lower(),
            "response_format": "b64_json",
        }
        if not _is_automatic_aspect(req.aspect_ratio):
            payload["aspect_ratio"] = normalize_image_aspect_value(req.aspect_ratio)
        return payload

    def build_edit_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        """Build the xAI image-edit JSON body with a data-URL reference image."""
        model = str(self.target.model or self.default_model)
        image = req.images[0]
        mime = normalize_image_mime(getattr(image, "mime_type", "") or "image/png")
        data_url = bytes_to_data_url(image.data, mime)
        payload: Dict[str, Any] = {
            "model": model,
            "prompt": req.prompt,
            "image": {"url": data_url, "type": "image_url"},
            "response_format": "b64_json",
        }
        if not _is_automatic_aspect(req.aspect_ratio):
            payload["aspect_ratio"] = normalize_image_aspect_value(req.aspect_ratio)
        if req.resolution:
            payload["resolution"] = str(req.resolution).lower()
        return payload

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        base = normalize_image_base_url(self.target.base_url) or self.default_base_url
        if req.images:
            url = f"{base}/v1/images/edits"
            payload = self.build_edit_payload(req)
        else:
            url = f"{base}/v1/images/generations"
            payload = self.build_payload(req)
        data, error = await self.post_json_data_or_error(url, payload, http_preview_limit=300)
        if error or data is None:
            return ImageGenerateResult(error=error or "接口未返回有效 JSON")
        return await self.result_from_response(data, req, base)


class HunyuanImageAdapter(SimpleOpenAIImageAdapter):
    default_base_url = "https://your-company.copilot.qq.com"
    default_model = "hy-image-3.5"

    def build_edit_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        return {
            "model": self.target.model or self.default_model,
            "prompt": req.prompt,
            "images": [
                {
                    "image_url": bytes_to_data_url(
                        image.data,
                        normalize_image_mime(image.mime_type or "image/png"),
                    )
                }
                for image in req.images
                if image.data
            ],
        }

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        base = normalize_image_base_url(self.target.base_url) or self.default_base_url
        if req.images:
            url = f"{base}/v1/images/edits"
            payload = self.build_edit_payload(req)
        else:
            url = f"{base}/v1/images/generations"
            payload = self.build_payload(req)
        data, error = await self.post_json_data_or_error(url, payload, http_preview_limit=300)
        if error or data is None:
            return ImageGenerateResult(error=error or "接口未返回有效 JSON")
        return await self.result_from_response(data, req, base)


class AgnesImageAdapter(BaseImageAdapter):
    default_base_url = "https://apihub.agnes-ai.com"
    default_model = "agnes-image-2.1-flash"

    def _reference_image_value(self, image: ImageReference) -> str:
        source_url = str(image.source_url or "").strip()
        if source_url.lower().startswith(("http://", "https://")):
            return source_url
        return bytes_to_data_url(image.data, image.mime_type)

    def build_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        model = self.target.model or self.default_model
        family = _agnes_image_family(model)
        payload: Dict[str, Any] = {
            "model": model,
            "prompt": req.prompt,
            "size": (
                map_aspect_ratio_to_agnes_size(req.aspect_ratio)
                if family == "v20"
                else _agnes_image_resolution(req.resolution)
            ),
        }
        if family != "v20" and not _is_automatic_aspect(req.aspect_ratio):
            payload["ratio"] = normalize_image_aspect_value(req.aspect_ratio)
        extra_body: Dict[str, Any] = {}
        if req.images:
            extra_body["image"] = [self._reference_image_value(image) for image in req.images if image.data]
            # Agnes 2.1/2.5 documents b64_json for image-to-image; 2.0 keeps
            # the URL response used by older deployments.
            extra_body["response_format"] = "b64_json" if family != "v20" else "url"
        if extra_body:
            payload["extra_body"] = extra_body
        return payload

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        base = normalize_image_base_url(self.target.base_url) or self.default_base_url
        url = f"{base}/v1/images/generations"
        payload = self.build_payload(req)
        data, error = await self.post_json_data_or_error(url, payload, http_preview_limit=300)
        if error or data is None:
            return ImageGenerateResult(error=error or "接口未返回有效 JSON")
        return await self.result_from_response(data, req, base, provider_name="Agnes", detailed_error=True)


# NovelAI default UC — keep very short; freeform user/preset text should not fight a long UC dump.
NAI_DEFAULT_NEGATIVE = "lowres, worst quality, bad anatomy, bad hands, extra digits, blurry, watermark, text"
NAI_DEFAULT_IMG2IMG_STRENGTH = 0.55


def _nai_negative_prompt(target: ImageModelTarget, request: Optional[ImageGenerateRequest] = None) -> str:
    extra = target.extra if isinstance(target.extra, Mapping) else {}
    configured = extra.get("novelai_negative_prompt", extra.get("negative_prompt"))
    base = NAI_DEFAULT_NEGATIVE if configured is None else str(configured).strip()
    requested = str(getattr(request, "negative_prompt", "") or "").strip()
    parts = list(dict.fromkeys(part.strip() for part in (base, requested) if part.strip()))
    return ", ".join(parts)


def _nai_img2img_strength(target: ImageModelTarget, request: Optional[ImageGenerateRequest] = None) -> float:
    requested = getattr(request, "img2img_strength", None)
    if requested is not None and not isinstance(requested, bool):
        try:
            strength = float(requested)
        except (TypeError, ValueError):
            strength = float("nan")
        if math.isfinite(strength) and 0 <= strength <= 1:
            return strength
    extra = target.extra if isinstance(target.extra, Mapping) else {}
    value = extra.get("novelai_img2img_strength", extra.get("img2img_strength"))
    if isinstance(value, bool):
        return NAI_DEFAULT_IMG2IMG_STRENGTH
    try:
        strength = float(value)
    except (TypeError, ValueError):
        return NAI_DEFAULT_IMG2IMG_STRENGTH
    return strength if math.isfinite(strength) and 0 <= strength <= 1 else NAI_DEFAULT_IMG2IMG_STRENGTH


def nai_size_dimensions(size: str = NAI_DEFAULT_SIZE) -> tuple[int, int]:
    width, height = normalize_nai_size(size).split("x")
    return int(width), int(height)


def _nai_character_caption(request: ImageGenerateRequest, negative: bool = False) -> Dict[str, Any]:
    key = "negative" if negative else "prompt"
    return {
        "base_caption": "",
        "char_captions": [{"char_caption": str(character.get(key) or ""),
            "centers": [{"x": 0.5, "y": 0.5}]} for character in request.nai_character_prompts],
    }


def novelai_model_family(model: str) -> str:
    """Resolve loose relay model names to the supported NAI model family."""
    compact = re.sub(r"[^a-z0-9]+", "-", str(model or "").strip().lower()).strip("-")
    if re.search(r"(?:^|-)diffusion-4-5(?:-|$)", compact):
        return "nai4.5"
    if re.search(r"(?:^|-)(?:nai-?5|v5|diffusion-5)(?:-|$)", compact):
        return "nai5"
    # Unknown/custom NAI names follow the 4.5-compatible payload. This keeps
    # relays that expose names such as Agnes-like aliases usable.
    return "nai4.5"


def _extract_image_bytes_from_nai_body(body: bytes, max_bytes: int = MAX_GENERATED_IMAGE_BYTES) -> Optional[bytes]:
    """Official NAI returns zip; gateways may return raw image bytes."""
    if not body:
        return None
    if looks_like_binary_image(body):
        if len(body) > max_bytes:
            raise ValueError(f"NovelAI 图片超过 {max_bytes} bytes")
        return body
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            entries = zf.infolist()
            images = [entry for entry in entries if entry.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
            for entry in images or entries[:1]:
                if entry.file_size > max_bytes:
                    raise ValueError(f"NovelAI ZIP 解压后的图片超过 {max_bytes} bytes")
                with zf.open(entry) as stream:
                    data = stream.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError(f"NovelAI ZIP 解压后的图片超过 {max_bytes} bytes")
                if data:
                    return data
    except zipfile.BadZipFile:
        pass
    return None


def _parse_nai_response_body(
    body: bytes, charset: str, max_response_bytes: int, max_image_bytes: Optional[int] = None,
) -> tuple[Optional[Any], str]:
    def parse(blob: bytes) -> tuple[Optional[Any], str]:
        image_limit = min(max_response_bytes, max_image_bytes) if max_image_bytes is not None else max_response_bytes
        image = _extract_image_bytes_from_nai_body(blob, image_limit)
        if image:
            return image, ""
        return parse_image_response_body(blob, charset)

    data, kind = parse(body)
    if data is not None or not body:
        return data, kind

    # Some native relays forward Brotli bytes without a usable Content-Encoding.
    import brotli

    decoder = brotli.Decompressor()
    try:
        decoded = decoder.process(body, output_buffer_limit=max_response_bytes + 1)
    except brotli.error:
        return data, kind
    if len(decoded) > max_response_bytes:
        raise ValueError(f"NovelAI 解压后的响应超过 {max_response_bytes} bytes")
    if not decoder.is_finished():
        return data, kind
    return parse(decoded)


class NovelAIImageAdapter(BaseImageAdapter):
    """NovelAI image channel.

    Modes (auto):
    - official (default): POST the configured native endpoint, or
      {base}/ai/generate-image for an API root. Bearer token; zip, raw image or JSON.
    - relay: NAI models selected from OpenAI-compatible channels use
      {base}/v1/chat/completions with the full NAI JSON dialect.
    - gateway: GET {base}/generate?...  (Nai2API / nai.sta1n.cn style)
      token query param; response raw image bytes.

    Source protocols: astrbot_plugin_nai_canvas, AstrBot_Nai2API, ppnai official body.
    """

    default_base_url = "https://api.novelai.net"
    default_model = "nai-diffusion-4-5-full"

    def _mode(self) -> str:
        base = str(self.target.base_url or self.default_base_url).strip().rstrip("/")
        parsed = urlsplit(base)
        path = parsed.path.lower().rstrip("/")
        if (self.target.extra or {}).get("novelai_transport") == "relay":
            return "relay"
        if path.endswith(("/ai", "/ai/generate-image")):
            return "official"
        # Common gateway hosts / path hints
        if any(k in (parsed.hostname or "").lower() for k in ("sta1n", "nai2api", "loliyc")) or path.endswith("/generate"):
            return "gateway"
        return "official"

    def _endpoint(self, mode: str) -> str:
        raw = str(self.target.base_url or self.default_base_url).strip().rstrip("/")
        if mode == "official":
            path = urlsplit(raw).path.rstrip("/")
            if not path:
                return f"{raw}/ai/generate-image"
            if path.lower().endswith("/ai"):
                return f"{raw}/generate-image"
            return raw
        base = normalize_image_base_url(raw) or self.default_base_url
        if mode == "relay":
            return build_openai_chat_completions_endpoint(base)
        # gateway
        if raw.lower().endswith("/generate"):
            return raw.rstrip("/")
        return f"{base.rstrip('/')}/generate"

    def build_relay_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        """Build the full NAI dialect expected inside a relay chat request."""
        width, height = nai_size_dimensions(req.nai_size)
        prompt = str(req.prompt or "").strip()
        model = self.target.model or self.default_model
        family = novelai_model_family(model)
        seed = normalize_nai_seed(req.seed)
        if seed is None:
            seed = random_nai_seed()
        user_payload: Dict[str, Any] = {
            "prompt": prompt,
            "size": [width, height],
            "width": width,
            "height": height,
            "steps": 28,
            "scale": 5.0,
            "sampler": "k_dpmpp_2m",
            "noise_schedule": "karras",
            "cfg_rescale": 0.0,
            "image_format": "png",
            "n_samples": 1,
            "negative_prompt": _nai_negative_prompt(self.target, req),
            "seed": seed,
        }
        # Preserve the family decision in diagnostics without adding an
        # unknown provider field to the upstream payload.
        logger.debug("[SelfieImage/NAI] relay model=%s family=%s", model, family)
        if req.nai_character_prompts:
            positive_caption = _nai_character_caption(req)
            positive_caption["base_caption"] = prompt
            negative_caption = _nai_character_caption(req, negative=True)
            negative_caption["base_caption"] = user_payload["negative_prompt"]
            user_payload["v4_prompt"] = {"caption": positive_caption, "use_coords": False, "use_order": True}
            user_payload["v4_negative_prompt"] = {"caption": negative_caption, "legacy_uc": False}
        if req.images:
            user_payload["strength"] = _nai_img2img_strength(self.target, req)
            user_payload["noise"] = 0
            user_payload["image"] = [
                bytes_to_data_url(item.data, item.mime_type or "image/png")
                for item in req.images
                if item.data
            ]
        return {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an image generation endpoint. The JSON object in the user "
                        "message is the authoritative NovelAI generation request. Preserve "
                        "all fields and return one generated image as URL, markdown image, "
                        "data URL, or base64."
                    ),
                },
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "stream": False,
        }

    def build_relay_fallback_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        """Build the minimal images/generations fallback for old relays."""
        width, height = nai_size_dimensions(req.nai_size)
        seed = normalize_nai_seed(req.seed)
        if seed is None:
            seed = random_nai_seed()
        return {
            "model": self.target.model or self.default_model,
            "prompt": "\n".join([str(req.prompt or "").strip(),
                *(str(c.get("prompt") or "") for c in req.nai_character_prompts)]).strip(),
            "negative_prompt": ", ".join(part for part in [_nai_negative_prompt(self.target, req),
                *(str(c.get("negative") or "") for c in req.nai_character_prompts)] if part),
            "size": f"{width}x{height}",
            "seed": seed,
            "n": 1,
            "response_format": "b64_json",
        }

    def build_official_payload(self, req: ImageGenerateRequest) -> Dict[str, Any]:
        width, height = nai_size_dimensions(req.nai_size)
        prompt = str(req.prompt or "").strip()
        negative = _nai_negative_prompt(self.target, req)
        seed = normalize_nai_seed(req.seed)
        if seed is None:
            seed = random_nai_seed()
        model = self.target.model or self.default_model
        parameters: Dict[str, Any] = {
            "params_version": 3,
            "width": width,
            "height": height,
            "scale": 5.0,
            "sampler": "k_dpmpp_2m",
            "steps": 28,
            "seed": seed,
            "n_samples": 1,
            "ucPreset": 0,
            "qualityToggle": False,
            "sm": False,
            "sm_dyn": False,
            "dynamic_thresholding": False,
            "controlnet_strength": 1,
            "legacy": False,
            "add_original_image": True,
            "cfg_rescale": 0,
            "noise_schedule": "karras",
            "legacy_v3_extend": False,
            "skip_cfg_above_sigma": None,
            "use_coords": False,
            "legacy_uc": False,
            "normalize_strength": 1,
            "inpaintImg2ImgStrength": 1,
            "noise": 0,
            "strength": 0.7,
            "negative_prompt": negative,
            "uc": negative,
            "v4_prompt": {
                "caption": {"base_caption": prompt, "char_captions": []},
                "use_coords": False,
                "use_order": True,
            },
            "v4_negative_prompt": {
                "caption": {"base_caption": negative, "char_captions": []},
                "legacy_uc": False,
            },
        }
        if req.nai_character_prompts:
            positive_caption = _nai_character_caption(req)
            positive_caption["base_caption"] = prompt
            negative_caption = _nai_character_caption(req, negative=True)
            negative_caption["base_caption"] = negative
            parameters["v4_prompt"]["caption"] = positive_caption
            parameters["v4_negative_prompt"]["caption"] = negative_caption
        action = "generate"
        if req.images:
            # img2img: first reference as base image (ppnai style bare base64)
            raw_b64 = base64.b64encode(req.images[0].data).decode("ascii")
            parameters["image"] = raw_b64
            parameters["strength"] = _nai_img2img_strength(self.target, req)
            parameters["noise"] = 0
            action = "img2img"
        return {
            "input": prompt,
            "model": model,
            "action": action,
            "parameters": parameters,
        }

    def build_gateway_params(self, req: ImageGenerateRequest) -> Dict[str, str]:
        width, height = nai_size_dimensions(req.nai_size)
        seed = normalize_nai_seed(req.seed)
        if seed is None:
            seed = random_nai_seed()
        params = {
            "token": str(self.target.api_key or "").strip(),
            "tag": "\n".join([str(req.prompt or "").strip(),
                *(str(c.get("prompt") or "") for c in req.nai_character_prompts)]).strip(),
            "model": self.target.model or self.default_model,
            "size": "横图" if width > height else "竖图" if width < height else "方图",
            "width": str(width),
            "height": str(height),
            "steps": "28",
            "scale": "6",
            "cfg": "0",
            "seed": str(seed),
            "sampler": "k_dpmpp_2m_sde",
            "noise_schedule": "karras",
            "nocache": "1",
            "negative": ", ".join(part for part in [_nai_negative_prompt(self.target, req),
                *(str(c.get("negative") or "") for c in req.nai_character_prompts)] if part),
        }
        return {k: v for k, v in params.items() if v is not None and str(v) != ""}

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        if not str(self.target.api_key or "").strip():
            return ImageGenerateResult(error="NovelAI 渠道缺少 API Token")
        if not str(req.prompt or "").strip():
            return ImageGenerateResult(error="提示词为空")

        mode = self._mode()
        url = self._endpoint(mode)
        proxy = str(self.target.proxy or "").strip() or None
        timeout = image_client_timeout(self.target.timeout)
        try:
            if mode == "official":
                payload = self.build_official_payload(req)
                headers = self.build_json_headers()
                async with self.session.post(url, json=payload, headers=headers, timeout=timeout, proxy=proxy) as response:
                    max_response_bytes = max(1024, int(self.target.extra.get("max_response_bytes") or MAX_GENERATED_RESPONSE_BYTES))
                    body, read_error = await self._read_response_bytes(response, max_response_bytes)
                    if read_error or body is None:
                        return ImageGenerateResult(error=read_error or "上游响应未完整接收")
                    charset = getattr(response, "charset", None) or "utf-8"
                    data, _kind = await media_to_thread(
                        _parse_nai_response_body, body, charset, max_response_bytes, req.max_image_bytes,
                    )
                    if response.status >= 400:
                        detail = (
                            await asyncio.to_thread(response_preview, data, 1000)
                            if data is not None
                            else body[:1000].decode(charset, errors="replace")
                        )
                        preview = await asyncio.to_thread(http_error_preview, detail, 400)
                        return ImageGenerateResult(error=f"HTTP {response.status}: {preview or 'NovelAI 请求失败'}")
                    if isinstance(data, bytes):
                        if len(data) > req.max_image_bytes:
                            return ImageGenerateResult(error=f"NovelAI 图片超过 {req.max_image_bytes} bytes")
                        return ImageGenerateResult(images=[data])
                    if data is not None:
                        return await self.result_from_response(
                            data, req, self.target.base_url, provider_name="NovelAI", detailed_error=True
                        )
                    ctype = response.headers.get("Content-Type", "")
                    return ImageGenerateResult(error=f"NovelAI 未返回可解析图片（Content-Type={ctype}）")
            if mode == "relay":
                data, error = await self.post_json_data_or_error(
                    url,
                    self.build_relay_payload(req),
                    http_preview_limit=500,
                )
                if not error and data is not None:
                    return await self.result_from_response(
                        data,
                        req,
                        normalize_image_base_url(self.target.base_url) or "",
                        provider_name="NovelAI",
                        detailed_error=True,
                    )
                # Only route-not-supported responses may fall back. A 400
                # parameter error must remain visible instead of duplicating a
                # billable request through a second endpoint.
                lowered = str(error or "").lower()
                if any(token in lowered for token in ("http 404", "http 405", "http 501", "not found", "method not allowed", "not implemented")):
                    if req.images:
                        return ImageGenerateResult(
                            error="NovelAI 中继端点不支持图生图，未退化为纯文生图重试"
                        )
                    base = normalize_image_base_url(self.target.base_url) or ""
                    fallback_url = f"{base}/v1/images/generations"
                    fallback_data, fallback_error = await self.post_json_data_or_error(
                        fallback_url,
                        self.build_relay_fallback_payload(req),
                        http_preview_limit=500,
                    )
                    if not fallback_error and fallback_data is not None:
                        return await self.result_from_response(
                            fallback_data, req, base, provider_name="NovelAI", detailed_error=True
                        )
                    return ImageGenerateResult(error=fallback_error or error or "NovelAI 中继请求失败")
                return ImageGenerateResult(error=error or "NovelAI 中继请求失败")
            # gateway GET
            if req.images:
                return ImageGenerateResult(error="当前 NovelAI 网关传输不支持图生图参考，已停止重试")
            params = self.build_gateway_params(req)
            # token in query — do not also send Authorization unless host wants both
            headers = {
                "Accept": "image/*,application/zip,application/json,*/*",
                "Connection": "keep-alive",
                "User-Agent": "AI-Cat/1.0",
            }
            async with self.session.get(url, params=params, headers=headers, timeout=timeout, proxy=proxy) as response:
                max_response_bytes = max(1024, int(self.target.extra.get("max_response_bytes") or MAX_GENERATED_RESPONSE_BYTES))
                body, read_error = await self._read_response_bytes(response, max_response_bytes)
                if read_error or body is None:
                    return ImageGenerateResult(error=read_error or "上游响应未完整接收")
                if response.status >= 400:
                    preview = body[:400].decode("utf-8", errors="replace")
                    return ImageGenerateResult(error=f"HTTP {response.status}: {preview or 'NAI 网关请求失败'}")
                image = await media_to_thread(
                    _extract_image_bytes_from_nai_body, body, min(max_response_bytes, req.max_image_bytes)
                )
                if image:
                    return ImageGenerateResult(images=[image])
                # some gateways wrap JSON
                try:
                    data = json.loads(body.decode("utf-8", errors="replace"))
                except Exception:
                    data = None
                if data is not None:
                    return await self.result_from_response(data, req, normalize_image_base_url(self.target.base_url) or "", provider_name="NovelAI", detailed_error=True)
                return ImageGenerateResult(error="NAI 网关未返回可解析图片")
        except asyncio.TimeoutError:
            return ImageGenerateResult(error=format_timeout_user_message("local", self.target.timeout))
        except Exception as exc:
            return ImageGenerateResult(error=str(exc) or "NovelAI 请求失败")


IMAGE_ADAPTER_TYPES: Dict[str, type[BaseImageAdapter]] = {
    "openai": OpenAIImageAdapter,
    "openai_chat": OpenAIChatImageAdapter,
    "gemini": GeminiImageAdapter,
    "gemini_openai": GeminiOpenAIImageAdapter,
    "z_image_gitee": ZImageAdapter,
    "jimeng2api": JimengImageAdapter,
    "grok": GrokImageAdapter,
    "agnes": AgnesImageAdapter,
    "novelai": NovelAIImageAdapter,
    "hunyuan": HunyuanImageAdapter,
}


def create_adapter(
    target: ImageModelTarget,
    session: aiohttp.ClientSession,
    download_session: Optional[aiohttp.ClientSession] = None,
) -> BaseImageAdapter:
    adapter_type = IMAGE_ADAPTER_TYPES.get(target.provider_type)
    if adapter_type is None:
        raise ValueError(f"未知生图渠道类型: {target.provider_type}")
    if download_session is None:
        # Keep third-party adapters with the historical two-argument
        # constructor compatible when no separate download transport is used.
        adapter = adapter_type(target, session)
    else:
        adapter = adapter_type(target, session, download_session)
    # Fail at the factory boundary if a provider was registered without a
    # concrete generation implementation, rather than much later in a task.
    if adapter.__class__.generate is BaseImageAdapter.generate:
        raise TypeError(f"生图渠道 {target.provider_type} 未实现 generate()")
    return adapter
