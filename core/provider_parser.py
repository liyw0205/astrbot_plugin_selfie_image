"""Provider response parsing and image extraction helpers."""

from __future__ import annotations

import json
import re
import base64
import asyncio
import time
from collections.abc import Sequence
from itertools import islice
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urljoin, urlsplit

import aiohttp

from .async_compat import gather_cancel_on_error
from .media_memory import media_to_thread
from .constants import IMAGE_DOWNLOAD_CONCURRENCY, MAX_GENERATED_IMAGE_BYTES
from .models import normalize_provider_type
from .proxy import IMAGE_DOWNLOAD_WAIT_SECONDS, http_proxy_url, image_download_timeout
from .utils import (
    IMAGE_EXTENSIONS,
    decode_base64_payload,
    decode_html_entities,
    looks_like_image_bytes,
    redact_sensitive_data,
    redact_sensitive_text,
)


def normalize_image_base_url(url: str) -> str:
    value = str(url or "").strip().rstrip("/")
    value = re.sub(r"/v1(?:/.*)?$", "", value, flags=re.I)
    value = re.sub(r"/chat/completions$", "", value, flags=re.I)
    value = re.sub(r"/images/(?:generations|edits)$", "", value, flags=re.I)
    return value


def build_openai_chat_completions_endpoint(base_url: str) -> str:
    """Always rebuild /v1/chat/completions from the truncated API root."""
    root = normalize_image_base_url(base_url) or "https://api.openai.com"
    return f"{root}/v1/chat/completions"


def normalize_gemini_base_url(url: str) -> str:
    value = str(url or "").strip().rstrip("/")
    value = re.sub(r"/v1beta(?:/.*)?$", "", value, flags=re.I)
    value = re.sub(r"/v1(?:/.*)?$", "", value, flags=re.I)
    return value


def build_model_list_urls(base_url: str, provider_type: str = "") -> List[str]:
    provider = normalize_provider_type(provider_type) or str(provider_type or "").strip().lower().replace("-", "_")
    if provider == "novelai":
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            return []
        return [base if urlsplit(base).path.rstrip("/").endswith("/models") else f"{base}/models"]
    if provider == "gemini":
        base = normalize_gemini_base_url(base_url)
        suffixes = ("/v1beta/models", "/v1/models", "/models")
    else:
        base = normalize_image_base_url(base_url)
        suffixes = ("/v1/models", "/models", "/v1beta/models")
    if not base:
        return []
    return [f"{base}{suffix}" for suffix in suffixes]


def provider_type_from_channel_payload(payload: Any, default: str = "openai") -> str:
    if isinstance(payload, dict):
        value = (
            payload.get("provider_type")
            or payload.get("providerType")
            or payload.get("api_type")
            or payload.get("apiType")
            or default
        )
    else:
        value = default
    return normalize_provider_type(value) or normalize_provider_type(default) or "openai"


def extract_model_ids_from_response(data: Any, *, preserve_order: bool = False) -> List[str]:
    """Read model identifiers without applying provider/model-name rules.

    ``preserve_order`` is used by the refresh endpoint so the cache follows the
    upstream list. The default keeps the historical sorted result for callers
    that use this helper as a set-like lookup.
    """
    result: List[str] = []
    seen: Set[str] = set()
    primary_keys = ("id", "name", "model", "model_id", "modelId", "model_name", "modelName", "slug")
    fallback_keys = ("display_name", "displayName")
    container_keys = ("data", "models", "items", "results", "list", "model_list", "modelList", "available_models", "availableModels", "model_ids", "modelIds")

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)

    def walk(value: Any, allow_mapping_keys: bool = False) -> None:
        if value is None:
            return
        if isinstance(value, str):
            add(value)
            return
        if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
            for item in value:
                walk(item)
            return
        if not isinstance(value, dict):
            return

        found_primary = False
        for key in primary_keys:
            if isinstance(value.get(key), str):
                add(value.get(key))
                found_primary = True
                if preserve_order:
                    break
        if not found_primary:
            for key in fallback_keys:
                if isinstance(value.get(key), str):
                    add(value.get(key))
                    if preserve_order:
                        break

        walked_container = False
        for key in container_keys:
            if key in value:
                walked_container = True
                walk(value.get(key), allow_mapping_keys=True)

        # Some gateways expose models as ``{"model-name": {...}}`` instead
        # of a list of objects. Only use mapping keys when the object itself
        # has no recognized model field/container, avoiding metadata leakage.
        if allow_mapping_keys and not found_primary and not walked_container:
            entries = [(str(key).strip(), item) for key, item in value.items() if str(key).strip()]
            nested_before = len(result)
            for _, item in entries:
                if isinstance(item, (dict, list, tuple)):
                    walk(item)
            if len(result) == nested_before:
                for key, _ in entries:
                    add(key)

    walk(data)
    return result if preserve_order else sorted(result)


def b64_to_bytes(value: str) -> bytes:
    return decode_base64_payload(value)


def extract_openai_images_data(
    data: Any,
    max_bytes: int = MAX_GENERATED_IMAGE_BYTES,
    stage_timings: Optional[Dict[str, float]] = None,
) -> List[bytes]:
    """Extract image bytes from a standard OpenAI Images API response.

    NewAPI / OpenAI-compatible relays typically return:
    ``{"data":[{"b64_json":"..."}]`` or ``{"data":[{"url":"..."}]}``.

    This fast path avoids running HTML/markdown URL extractors over multi-megabyte
    base64 strings, which can stall the AstrBot event loop and leave web tests
    stuck in ``running`` even after the upstream already succeeded.
    """
    decode_elapsed = 0.0
    decode_count = 0

    def decode_payload(value: str) -> bytes:
        nonlocal decode_elapsed, decode_count
        decode_started = time.monotonic()
        try:
            return b64_to_bytes(value)
        finally:
            decode_count += 1
            decode_elapsed += time.monotonic() - decode_started

    def record_decode_timing() -> None:
        if stage_timings is not None and decode_count:
            stage_timings["image_base64_decode"] = round(
                max(0.0, min(86400.0, decode_elapsed)), 3
            )

    if isinstance(data, (bytes, bytearray)) and looks_like_binary_image(bytes(data)):
        image = bytes(data)
        return [image] if len(image) <= max_bytes else []
    if isinstance(data, str) and looks_like_raw_base64_image(data):
        try:
            image = decode_payload(data)
        except Exception:
            image = b""
        record_decode_timing()
        if image and len(image) <= max_bytes and looks_like_binary_image(image):
            return [image]
        return []
    if not isinstance(data, dict):
        return []
    items = data.get("data")
    if not isinstance(items, list) or not items:
        return []

    images: List[bytes] = []
    seen: Set[tuple] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_b64 = item.get("b64_json") or item.get("b64") or item.get("base64")
        if isinstance(raw_b64, str) and raw_b64.strip():
            try:
                image = decode_payload(raw_b64)
            except Exception:
                image = b""
            if image and len(image) <= max_bytes and looks_like_binary_image(image):
                key = (len(image), image[:32])
                if key not in seen:
                    images.append(image)
                    seen.add(key)
                continue
        # URL-only items are handled by the generic path (needs async download).
    record_decode_timing()
    return images


def http_error_preview(text: str, limit: int = 500) -> str:
    raw = str(text or "").strip()
    preview = raw

    def first_error_text(value: Any) -> str:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, dict):
            for key in ("message", "detail", "error_description", "description", "msg", "reason", "error"):
                if key in value:
                    found = first_error_text(value.get(key))
                    if found:
                        return found
            for key in ("errors", "error_messages"):
                if key in value:
                    found = first_error_text(value.get(key))
                    if found:
                        return found
        if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
            for item in value:
                found = first_error_text(item)
                if found:
                    return found
        return ""

    try:
        data = json.loads(raw)
        preview = first_error_text(data) or raw
    except Exception:
        pass
    preview = re.sub(r"\s+", " ", preview).strip()
    return redact_sensitive_text(preview)[:limit]


_PREVIEW_SENSITIVE_KEYS = {
    "api_key", "apikey", "api-key", "token", "secret", "authorization", "password",
    "proxy", "cookie", "set-cookie",
}
_TRUNCATED_JSON_SECRET_RE = re.compile(
    r"(?i)([\"'](?:api[_-]?key|apikey|token|secret|authorization|password|proxy|cookie|set-cookie|"
    r"x-api-key|x-goog-api-key|[A-Za-z0-9_-]*(?:token|secret|api[_-]?key))[\"']\s*:\s*[\"'])[^\"']*$"
)


def _preview_key_is_sensitive(key: Any) -> bool:
    text = str(key or "").strip().lower()
    return (
        text in _PREVIEW_SENSITIVE_KEYS
        or text.endswith(("_token", "-token", "_secret", "-secret", "secret", "token", "apikey", "_api_key", "-api-key"))
        or "api_key" in text
        or "api-key" in text
    )


def _bounded_preview_value(value: Any, char_budget: List[int], node_budget: List[int], depth: int = 0) -> Any:
    if char_budget[0] <= 0 or node_budget[0] <= 0 or depth > 8:
        return "[truncated]"
    node_budget[0] -= 1
    if isinstance(value, str):
        take = min(len(value), char_budget[0])
        char_budget[0] -= take
        return value[:take] + ("..." if take < len(value) else "")
    if isinstance(value, (bytes, bytearray)):
        return f"<binary response: {len(value)} bytes>"
    if isinstance(value, dict):
        pairs = list(islice(value.items(), 64))
        priority = {"error", "errors", "detail", "message", "msg", "reason", "description"}
        pairs.sort(key=lambda pair: (0 if str(pair[0]).strip().lower() in priority else 1))
        result: Dict[str, Any] = {}
        for key, item in pairs:
            if char_budget[0] <= 0 or node_budget[0] <= 0:
                break
            safe_key = str(key)[:128]
            result[safe_key] = (
                ("[REDACTED]" if item else item) if _preview_key_is_sensitive(key)
                else _bounded_preview_value(item, char_budget, node_budget, depth + 1)
            )
        return result
    if isinstance(value, (list, tuple)):
        result = []
        for item in islice(value, 32):
            if char_budget[0] <= 0 or node_budget[0] <= 0:
                break
            result.append(_bounded_preview_value(item, char_budget, node_budget, depth + 1))
        return result
    return value


def response_preview(value: Any, limit: int = 1000) -> str:
    try:
        output_limit = max(0, int(limit))
    except (TypeError, ValueError):
        output_limit = 1000
    if output_limit == 0:
        return ""
    # Only a small margin beyond the visible preview is needed for redaction.
    # In particular, never run secret-scanning regexes over multi-megabyte image data.
    scan_limit = min(output_limit + 256, 2048)
    if isinstance(value, str):
        preview = value[:scan_limit]
        truncated = len(value) > scan_limit
    elif isinstance(value, (bytes, bytearray)):
        preview = f"<binary response: {len(value)} bytes>"
        truncated = False
    else:
        bounded = _bounded_preview_value(value, [scan_limit], [256])
        try:
            preview = json.dumps(redact_sensitive_data(bounded), ensure_ascii=False)
        except Exception:
            preview = str(bounded)[:scan_limit]
        truncated = len(preview) > scan_limit
    preview = preview[:scan_limit]
    preview = redact_sensitive_text(preview)
    if truncated:
        preview = _TRUNCATED_JSON_SECRET_RE.sub(r"\1[REDACTED]", preview)
    return preview[:output_limit]


def clean_image_url(url: str) -> str:
    text = decode_html_entities(str(url or "")).strip()
    if text.startswith("<") and ">" in text:
        candidate, rest = text[1:].split(">", 1)
        rest = rest.strip()
        if not rest or re.fullmatch(r"(?:\"[^\"]*\"|'[^']*'|\([^)]*\))", rest):
            text = candidate.strip()
    else:
        match = re.match(r"^(\S+?)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))$", text, flags=re.I)
        if match:
            text = match.group(1)
    text = text.strip("<> \t\r\n").rstrip(".,;:]}，。！？、；：")
    while text.endswith(")") and "(" not in text:
        text = text[:-1].strip()
    return text


def looks_like_binary_image(data: bytes) -> bool:
    return looks_like_image_bytes(data)


def looks_like_raw_base64_image(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if raw.lower().startswith(("data:image/", "base64://")):
        return True
    compact = re.sub(r"\s+", "", raw)
    if len(compact) < 32:
        return False
    if not re.fullmatch(r"[A-Za-z0-9+/_=-]+", compact):
        return False
    # Only sniff the header here; the extraction stage decodes the body once.
    image = decode_base64_payload(compact[:128])
    return bool(image) and looks_like_binary_image(image)


def parse_image_response_body(blob: bytes, charset: str = "utf-8") -> tuple[Optional[Any], str]:
    """Parse JSON, mixed keepalive/SSE text, a quoted/plain base64 image, or raw image bytes."""
    if looks_like_binary_image(blob):
        return blob, ""
    try:
        text = blob.decode(charset, errors="replace")
    except Exception:
        text = blob.decode("utf-8", errors="replace")
    stripped = text.strip()
    if not stripped:
        return None, "empty"
    try:
        return json.loads(stripped), ""
    except json.JSONDecodeError:
        mixed = extract_mixed_image_payload(stripped)
        if mixed is not None:
            return mixed, ""
        if looks_like_raw_base64_image(stripped):
            return stripped, ""
        return None, "non-json"


_MIXED_DATA_IMAGE_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+(?:;[^,\s\"'<>;]*)*;base64,[A-Za-z0-9+/=_-]+",
    flags=re.I,
)
_MIXED_RAW_B64_RE = re.compile(r"(?:iVBOR|UklGR|/9j/|R0lGOD|AAAAFGZ0eXBhdmlm)[A-Za-z0-9+/_=-]{80,}")
_MIXED_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>]+", flags=re.I)


def extract_mixed_image_payload(text: str) -> Optional[Dict[str, Any]]:
    """Pull image data URLs / raw base64 / image links out of mixed keepalive text.

    Do not reuse extract_image_urls_from_text() here. That HTML/markdown scraper
    includes a relative-path regex that backtracks on multi-megabyte base64 and
    stalls the AstrBot process (CPython holds the GIL while matching).
    """
    b64_items: List[str] = []
    seen: Set[str] = set()
    for match in _MIXED_DATA_IMAGE_RE.finditer(text):
        item = match.group(0)
        if item not in seen:
            seen.add(item)
            b64_items.append(item)
    if not b64_items:
        for match in _MIXED_RAW_B64_RE.finditer(text):
            candidate = match.group(0)
            if candidate in seen:
                continue
            if looks_like_raw_base64_image(candidate):
                seen.add(candidate)
                b64_items.append(candidate)

    urls: Set[str] = set()
    unused_b64: Set[str] = set()
    unused_others: Set[str] = set()
    for match in _MIXED_HTTP_URL_RE.finditer(text):
        add_maybe_image_url(match.group(0), unused_b64, urls, unused_others)
    url_items = list(urls)

    if not b64_items and not url_items:
        return None
    data: List[Dict[str, str]] = []
    for item in b64_items:
        data.append({"b64_json": item})
    for item in url_items:
        data.append({"url": item})
    return {"data": data}


async def fetch_generated_image_url(
    session: aiohttp.ClientSession,
    url: str,
    timeout: int,
    referer: str = "https://flow.google/",
    max_bytes: int = MAX_GENERATED_IMAGE_BYTES,
    proxy: str = "",
    diagnostics: Optional[List[str]] = None,
) -> Optional[bytes]:
    text = clean_image_url(url)
    if not text:
        return None
    if text.lower().startswith(("data:image/", "base64://")):
        data = await asyncio.to_thread(b64_to_bytes, text)
        return data if data and len(data) <= max_bytes and looks_like_binary_image(data) else None
    if not text.lower().startswith(("http://", "https://")):
        return None
    headers = {
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
        # Match the client identity used by generation requests. Some relay
        # CDNs reject the default aiohttp identity when serving result URLs.
        "User-Agent": "AI-Cat/1.0",
        "Referer": referer,
    }
    # Keep diagnostics useful without recording signed URLs or API tokens.
    try:
        parsed_url = urlsplit(text)
        url_label = f"{parsed_url.hostname or 'unknown'}{parsed_url.path or '/'}"
    except ValueError:
        url_label = "invalid-url"
    try:
        # HTTP(S) proxies are request-level aiohttp options. SOCKS proxies
        # must be represented by the session connector; passing a socks URL
        # here makes aiohttp send a SOCKS handshake to an HTTP endpoint.
        request_proxy = http_proxy_url(proxy) if str(proxy or "").strip() else None
        async with session.get(
            text,
            headers=headers,
            timeout=image_download_timeout(timeout),
            allow_redirects=True,
            proxy=request_proxy,
        ) as response:
            if response.status >= 400:
                if diagnostics is not None:
                    diagnostics.append(f"{url_label}: HTTP {response.status}")
                return None
            content_type = str(response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            binary_content_types = {"application/octet-stream", "binary/octet-stream", "application/binary", "application/x-binary"}
            if content_type and not content_type.startswith("image/") and content_type not in binary_content_types:
                if diagnostics is not None:
                    diagnostics.append(f"{url_label}: 内容类型 {content_type or '未知'}")
                return None
            content_length = response.headers.get("content-length", "")
            try:
                if content_length and int(content_length) > max_bytes:
                    if diagnostics is not None:
                        diagnostics.append(f"{url_label}: 响应超过 {max_bytes} bytes")
                    return None
            except (TypeError, ValueError):
                pass
            chunks: List[bytes] = []
            total = 0
            async for chunk in response.content.iter_chunked(64 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    if diagnostics is not None:
                        diagnostics.append(f"{url_label}: 响应超过 {max_bytes} bytes")
                    return None
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                if diagnostics is not None:
                    diagnostics.append(f"{url_label}: 空响应")
                return None
            if not looks_like_binary_image(data):
                if diagnostics is not None:
                    diagnostics.append(f"{url_label}: 响应不是图片")
                return None
            return data
    except asyncio.TimeoutError:
        if diagnostics is not None:
            diagnostics.append(f"{url_label}: 下载超时（{IMAGE_DOWNLOAD_WAIT_SECONDS}s）")
        return None
    except Exception as exc:
        if diagnostics is not None:
            # Exception text from aiohttp can echo the signed URL or proxy
            # credentials. Keep the diagnostic category, while exposing only
            # the already-sanitized host/path label above.
            diagnostics.append(f"{url_label}: {type(exc).__name__}")
        return None


def add_maybe_image_url(value: str, b64: Set[str], urls: Set[str], others: Set[str]) -> None:
    url = clean_image_url(value)
    if not url:
        return
    if url.lower().startswith(("data:image/", "base64://")):
        b64.add(url)
    elif url.lower().startswith(("http://", "https://")):
        urls.add(url)
    else:
        others.add(url)


def add_srcset_image_urls(value: str, b64: Set[str], urls: Set[str], others: Set[str]) -> None:
    for item in str(value or "").split(","):
        candidate = item.strip().split(None, 1)[0] if item.strip() else ""
        lowered = candidate.lower()
        if lowered.startswith("data:image/") and "," not in candidate:
            continue
        if lowered.startswith(("http://", "https://", "data:image/", "base64://")) or looks_like_relative_image_url(candidate):
            add_maybe_image_url(candidate, b64, urls, others)


def add_html_image_candidate(value: str, b64: Set[str], urls: Set[str], others: Set[str]) -> None:
    candidate = clean_image_url(value)
    lowered = candidate.lower()
    if lowered.startswith(("http://", "https://", "data:image/", "base64://")) or looks_like_relative_image_url(candidate):
        add_maybe_image_url(candidate, b64, urls, others)


def looks_like_relative_image_url(value: str) -> bool:
    text = clean_image_url(value)
    if not text or re.search(r"\s", text):
        return False
    if text.lower().startswith(("http://", "https://", "data:image/")):
        return False
    path = text.split("?", 1)[0].split("#", 1)[0].lower()
    return text.startswith(("/", "./", "../")) or path.endswith(tuple(IMAGE_EXTENSIONS))


def extract_image_urls_from_text(text: str) -> Dict[str, List[str]]:
    raw = decode_html_entities(str(text or "")).replace("\\/", "/")
    raw = re.sub(r"\\x23", "#", raw, flags=re.I)
    raw = re.sub(r"\\x2b", "+", raw, flags=re.I)
    raw = re.sub(r"\\x2f", "/", raw, flags=re.I)
    raw = re.sub(r"\\x26", "&", raw, flags=re.I)
    raw = re.sub(r"\\x3a", ":", raw, flags=re.I)
    raw = re.sub(r"\\x3d", "=", raw, flags=re.I)
    raw = re.sub(r"\\x3f", "?", raw, flags=re.I)
    raw = re.sub(r"\\u0023", "#", raw, flags=re.I)
    raw = re.sub(r"\\u002b", "+", raw, flags=re.I)
    raw = re.sub(r"\\u002f", "/", raw, flags=re.I)
    raw = re.sub(r"\\u0026", "&", raw, flags=re.I)
    raw = re.sub(r"\\u003a", ":", raw, flags=re.I)
    raw = re.sub(r"\\u003d", "=", raw, flags=re.I)
    raw = re.sub(r"\\u003f", "?", raw, flags=re.I)
    b64: Set[str] = set()
    urls: Set[str] = set()
    others: Set[str] = set()

    # Base64 can contain long path-like runs. Remove inline images before the
    # HTML/relative-path regexes so their backtracking cannot stall AstrBot.
    def take_inline_image(match: re.Match[str]) -> str:
        b64.add(match.group(0))
        return ""

    raw = _MIXED_DATA_IMAGE_RE.sub(take_inline_image, raw)
    raw = re.sub(r"base64://[A-Za-z0-9+/=_-]+", take_inline_image, raw, flags=re.I)

    for match in re.finditer(r"!?\[[^\]]*]\(([\s\S]*?)\)", raw):
        inside = str(match.group(1) or "").strip()
        if inside:
            add_maybe_image_url(inside, b64, urls, others)

    for match in re.finditer(r"<img[^>]+src=[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_maybe_image_url(match.group(1), b64, urls, others)

    for match in re.finditer(r"<img[^>]+src=([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_maybe_image_url(match.group(1), b64, urls, others)

    for match in re.finditer(r"<(?:img|source)[^>]+srcset=[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_srcset_image_urls(match.group(1), b64, urls, others)

    for match in re.finditer(r"<(?:img|source)[^>]+srcset=([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_srcset_image_urls(match.group(1), b64, urls, others)

    for match in re.finditer(r"<(?:a|link)[^>]+href=[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    for match in re.finditer(r"<(?:a|link)[^>]+href=([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    for match in re.finditer(r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    for match in re.finditer(r"<meta[^>]+content=([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    image_attr_names = r"(?:poster|background)"
    for match in re.finditer(rf"<[^>]+\s{image_attr_names}\s*=\s*[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    for match in re.finditer(rf"<[^>]+\s{image_attr_names}\s*=\s*([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    embedded_image_attrs = r"(?:src|data)"
    for match in re.finditer(rf"<(?:source|object|embed)\b[^>]*\s{embedded_image_attrs}\s*=\s*[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    for match in re.finditer(rf"<(?:source|object|embed)\b[^>]*\s{embedded_image_attrs}\s*=\s*([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    lazy_image_attrs = r"(?:data-src|data-original|data-lazy-src|data-url)"
    for match in re.finditer(rf"<[^>]+\s{lazy_image_attrs}\s*=\s*[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    for match in re.finditer(rf"<[^>]+\s{lazy_image_attrs}\s*=\s*([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_html_image_candidate(match.group(1), b64, urls, others)

    lazy_srcset_attrs = r"(?:data-srcset|data-lazy-srcset|data-original-srcset)"
    for match in re.finditer(rf"<[^>]+\s{lazy_srcset_attrs}\s*=\s*[\"']([^\"']+)[\"'][^>]*>", raw, flags=re.I):
        add_srcset_image_urls(match.group(1), b64, urls, others)

    for match in re.finditer(rf"<[^>]+\s{lazy_srcset_attrs}\s*=\s*([^\s\"'>]+)[^>]*>", raw, flags=re.I):
        add_srcset_image_urls(match.group(1), b64, urls, others)

    for match in re.finditer(r"url\(\s*([\"']?)(.*?)\1\s*\)", raw, flags=re.I):
        add_html_image_candidate(match.group(2), b64, urls, others)

    for match in re.finditer(r"(?<!:)//[^\s\"'<>]+", raw):
        add_maybe_image_url(match.group(0), b64, urls, others)

    for match in re.finditer(r"https?://[^\s\"'<>]+", raw):
        add_maybe_image_url(match.group(0), b64, urls, others)

    ext_pattern = "|".join(re.escape(ext.lstrip(".")) for ext in sorted(IMAGE_EXTENSIONS, key=len, reverse=True))
    relative_image_pattern = (
        rf"(?<![\w:/.-])(?:\.{{0,2}}/)?[A-Za-z0-9_./~%+-]+\.({ext_pattern})(?:[?#][^\s\"'<>]*)?"
    )
    for match in re.finditer(relative_image_pattern, raw, flags=re.I):
        add_html_image_candidate(match.group(0), b64, urls, others)

    return {"b64": list(b64), "urls": list(urls), "others": list(others)}


def collect_images_from_unknown(value: Any) -> Dict[str, List[str]]:
    b64: Set[str] = set()
    urls: Set[str] = set()
    others: Set[str] = set()

    def walk(item: Any) -> None:
        if item is None:
            return
        if isinstance(item, (bytes, bytearray)):
            if looks_like_binary_image(bytes(item)):
                b64.add("data:image/png;base64," + base64.b64encode(bytes(item)).decode("ascii"))
            return
        if isinstance(item, str):
            text = item.strip()
            if not text:
                return
            # Large base64 blobs are image payloads, not HTML/markdown to scrape.
            # Running extract_image_urls_from_text() over multi-MB strings is very expensive.
            if text.lower().startswith(("data:image/", "base64://")):
                b64.add(text)
                return
            if len(text) > 1000 and re.fullmatch(r"[A-Za-z0-9+/=_-]+", text):
                b64.add(text)
                return
            if len(text) > 100 and re.fullmatch(r"[A-Za-z0-9+/=_-]+", text):
                b64.add(text)
                return
            extracted = extract_image_urls_from_text(item)
            b64.update(extracted["b64"])
            urls.update(extracted["urls"])
            others.update(extracted["others"])
            if looks_like_relative_image_url(text):
                others.add(text)
            json_candidates: List[str] = []
            fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.I)
            json_candidates.append(fenced.group(1).strip() if fenced else text)
            json_candidates.extend(match.group(1).strip() for match in re.finditer(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.I))
            jsonp = re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\(\s*({[\s\S]*}|\[[\s\S]*])\s*\)\s*;?", text)
            if jsonp:
                json_candidates.append(jsonp.group(1).strip())
            for match in re.finditer(r"<script[^>]*>([\s\S]*?)</script>", text, flags=re.I):
                script_text = match.group(1).strip()
                json_candidates.append(script_text)
                assigned_json = re.search(r"=\s*({[\s\S]*}|\[[\s\S]*])\s*;?\s*$", script_text)
                if assigned_json:
                    json_candidates.append(assigned_json.group(1).strip())
                script_jsonp = re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\(\s*({[\s\S]*}|\[[\s\S]*])\s*\)\s*;?", script_text)
                if script_jsonp:
                    json_candidates.append(script_jsonp.group(1).strip())
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("data:"):
                    payload = stripped.split(":", 1)[1].strip()
                    if payload and payload != "[DONE]":
                        json_candidates.append(payload)
            seen_json: Set[str] = set()
            for json_text in json_candidates:
                if not json_text.startswith(("{", "[")):
                    continue
                if json_text in seen_json:
                    continue
                seen_json.add(json_text)
                try:
                    walk(json.loads(json_text))
                except Exception:
                    pass
            return
        if isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray, str)):
            for child in item:
                walk(child)
            return
        if not isinstance(item, dict):
            return

        b64_keys = (
            "b64_json",
            "b64",
            "base64",
            "base64_data",
            "base64Data",
            "data",
            "image_base64",
            "imageBase64",
            "image_b64",
            "imageB64",
            "base64_image",
            "base64Image",
            "image_data",
            "imageData",
            "encoded_image",
            "encodedImage",
        )
        for key in b64_keys:
            if key in item and isinstance(item[key], str):
                text = item[key].strip()
                if text:
                    if text.lower().startswith(("data:image/", "base64://")):
                        b64.add(text)
                    elif len(text) > 100:
                        b64.add(text)

        urlish_keys = (
            "url",
            "uri",
            "href",
            "src",
            "link",
            "location",
            "image",
            "imageUri",
            "image_uri",
            "imageUrl",
            "image_url",
            "imagePath",
            "image_path",
            "output",
            "outputUrl",
            "output_url",
            "artifact",
            "artifacts",
            "asset",
            "assets",
            "resource",
            "resources",
            "resource_url",
            "resourceUrl",
            "file",
            "files",
            "file_url",
            "fileUrl",
            "path",
            "file_path",
            "filePath",
            "asset_url",
            "assetUrl",
            "artifact_url",
            "artifactUrl",
            "download_url",
            "downloadUrl",
            "downloadURL",
            "media_url",
            "mediaUrl",
            "public_url",
            "publicUrl",
            "result_url",
            "resultUrl",
            "signed_url",
            "signedUrl",
            "cdn_url",
            "cdnUrl",
            "secure_url",
            "secureUrl",
            "source_url",
            "sourceUrl",
            "original_url",
            "originalUrl",
            "preview_url",
            "previewUrl",
            "thumbnail_url",
            "thumbnailUrl",
            "thumb_url",
            "thumbUrl",
        )
        text_keys = ("content", "text")
        for key in (*urlish_keys, *text_keys):
            field_value = item.get(key)
            if isinstance(field_value, str):
                if key in urlish_keys and (
                    field_value.lower().startswith(("http://", "https://", "data:image/"))
                    or looks_like_relative_image_url(field_value)
                ):
                    add_maybe_image_url(field_value, b64, urls, others)
                else:
                    walk(field_value)
            elif isinstance(field_value, dict):
                nested_url = field_value.get("url") or field_value.get("uri")
                if isinstance(nested_url, str):
                    add_maybe_image_url(nested_url, b64, urls, others)
                walk(field_value)
            else:
                walk(field_value)

        inline_data = item.get("inline_data") or item.get("inlineData")
        if isinstance(inline_data, dict) and isinstance(inline_data.get("data"), str):
            b64.add(inline_data["data"].strip())

        for child in item.values():
            walk(child)

    walk(value)
    return {"b64": list(b64), "urls": list(urls), "others": list(others)}


async def images_from_response_unknown(
    session: aiohttp.ClientSession,
    data: Any,
    timeout: int,
    max_bytes: int = MAX_GENERATED_IMAGE_BYTES,
    proxy: str = "",
    base_url: str = "",
    download_diagnostics: Optional[List[str]] = None,
    collected: Optional[Dict[str, List[str]]] = None,
    stage_timings: Optional[Dict[str, float]] = None,
) -> List[bytes]:
    if not isinstance(collected, dict):
        collected = await asyncio.to_thread(collect_images_from_unknown, data)
    decode_started = time.monotonic()
    images = await media_to_thread(_decode_collected_base64_images, collected, max_bytes, download_diagnostics)
    if stage_timings is not None and collected.get("b64"):
        stage_timings["image_base64_decode"] = round(
            max(0.0, min(86400.0, time.monotonic() - decode_started)), 3
        )
    seen = {(len(image), image[:32]) for image in images}

    download_urls: List[str] = []
    seen_urls = set()
    for item in collected.get("urls") or []:
        url = str(item or "").strip()
        if url and url not in seen_urls:
            download_urls.append(url)
            seen_urls.add(url)
    if base_url:
        for item in collected.get("others") or []:
            url = resolve_response_url(str(item or ""), base_url)
            if url.lower().startswith(("http://", "https://")) and url not in seen_urls:
                download_urls.append(url)
                seen_urls.add(url)

    if download_urls:
        download_started = time.monotonic()
        try:
            async def download_one(url: str) -> tuple[Optional[bytes], List[str]]:
                diagnostics: List[str] = []
                image = await fetch_generated_image_url(
                    session,
                    url,
                    timeout,
                    max_bytes=max_bytes,
                    proxy=proxy,
                    diagnostics=diagnostics,
                )
                return image, diagnostics

            for offset in range(0, len(download_urls), IMAGE_DOWNLOAD_CONCURRENCY):
                batch = download_urls[offset:offset + IMAGE_DOWNLOAD_CONCURRENCY]
                results = await gather_cancel_on_error(download_one(url) for url in batch)
                for image, diagnostics in results:
                    if download_diagnostics is not None:
                        download_diagnostics.extend(diagnostics)
                    key = (len(image or b""), (image or b"")[:32])
                    if image and key not in seen:
                        images.append(image)
                        seen.add(key)
        finally:
            if stage_timings is not None:
                stage_timings["result_url_download"] = round(
                    max(0.0, min(86400.0, time.monotonic() - download_started)), 3
                )

    return images


def _decode_collected_base64_images(
    collected: Dict[str, List[str]], max_bytes: int, diagnostics: Optional[List[str]] = None,
) -> List[bytes]:
    images: List[bytes] = []
    seen = set()

    def report(reason: str) -> None:
        if diagnostics is not None and len(diagnostics) < 3:
            diagnostics.append(reason)

    for index, item in enumerate(collected.get("b64") or [], 1):
        label = f"Base64 图片 {index}"
        try:
            image = b64_to_bytes(item)
        except Exception as exc:
            report(f"{label}解码失败（编码长度 {len(item)}，{type(exc).__name__}）")
            continue
        if not image:
            report(f"{label}解码失败（编码长度 {len(item)}）")
            continue
        if not looks_like_binary_image(image):
            report(f"{label}解码后不是图片（{len(image)} bytes）")
            continue
        if len(image) > max_bytes:
            report(f"{label}大小 {len(image)} bytes 超过接收上限 {max_bytes} bytes")
            continue
        key = (len(image), image[:32])
        if image and key not in seen:
            images.append(image)
            seen.add(key)
    return images


def resolve_response_url(img_url: str, base_url: str) -> str:
    value = clean_image_url(img_url)
    if value.lower().startswith(("http://", "https://", "data:")):
        return value
    if value.startswith("//"):
        scheme = urlsplit(str(base_url or "")).scheme or "https"
        if scheme not in {"http", "https"}:
            scheme = "https"
        return f"{scheme}:{value}"
    api_root = normalize_image_base_url(base_url)
    if api_root.endswith("/v1"):
        api_root = api_root[:-3]
    return urljoin(api_root.rstrip("/") + "/", value.lstrip("/"))
