"""Shared parsing and preset expansion for image command entry points."""

from __future__ import annotations

import random
import re
from typing import Any, Dict, List, Optional, Tuple

from ..core.utils import (
    REFERENCE_IMAGE_COMMANDS,
    _clean_generation_prompt_mentions,
    _command_inline_text,
    clean_quoted_material_prompt,
    extract_quote_text,
)
from ..cos.cos_looks import cos_script_requests_multi_person
from ..prompts.command_parser import (
    ParsedImageCommand,
    build_parsed_image_command,
    command_tokens_for_count,
    expand_cos_user_text_with_preset,
    expand_user_text_with_preset,
    extract_command_count,
    extract_model_option,
    extract_template_options,
    normalize_count,
    normalize_preset_input,
    parse_count_token,
    parse_prompt_options,
    preset_reference_pattern,
    resolve_image_preset,
    split_attached_count_token,
    split_preset_command,
    typed_prompt_body,
)
from ..prompts.group_prompt_pool import requested_group_aspect_ratio

CACHED_IMAGE_COMMAND_ATTR = "_selfie_cached_image_command"
_DEFAULT_COMMAND_NAMES = (*REFERENCE_IMAGE_COMMANDS, "看看cos")


def _strip_quoted_generation_options(text: str) -> str:
    """Keep quoted option-looking text from controlling the current image task."""
    option = re.compile(
        r"(?<!\S)--?(?:ar|aspect(?:_ratio)?|ratio|format|output[-_]format|res|resolution|quality|size)"
        r"(?:[ \t]*[=:][ \t]*|[ \t]+)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s]+)",
        re.IGNORECASE,
    )
    return option.sub("", str(text or ""))


class CosPresetConflict(ValueError):
    """A requested preset cannot be used for a single-subject COS shot."""


class _CosPresetResolver:
    """Keep compatible random pools local to one COS batch."""

    def __init__(self, presets: Any) -> None:
        from ..studio.studio import dynamic_prompt_preset_groups

        self.load = presets.load
        self.list = presets.list
        self._resolve = presets.resolve
        self._groups = dict(dynamic_prompt_preset_groups())
        self._compatible: Dict[str, List[Dict[str, Any]]] = {}

    def resolve(self, name: str) -> Dict[str, str]:
        if name not in self._groups:
            resolved = self._resolve(name)
            if cos_script_requests_multi_person(resolved.get("prompt", "")):
                raise CosPresetConflict(name)
            return resolved
        if name not in self._compatible:
            self._compatible[name] = [
                item for item in self._groups[name]
                if str(item.get("prompt") or "").strip()
                and not cos_script_requests_multi_person(item["prompt"])
            ]
        choices = self._compatible[name]
        if not choices:
            raise CosPresetConflict(name)
        return {"preset_name": name, "prompt": random.choice(choices)["prompt"]}


def _infer_command_names(event: Any) -> Tuple[str, ...]:
    from ..core.utils import extract_event_text

    text = extract_event_text(event) or ""
    import re

    stripped = re.sub(r"^\s*(?:@[^\s@]+\s*)+", "", text)
    match = re.match(r"^[/!！.]?([^\s]+)", stripped)
    if match:
        head = match.group(1)
        for name in _DEFAULT_COMMAND_NAMES:
            if head.lower() == name.lower():
                return (name,)
    return ()


def cached_image_command(
    event: Any,
    command: Any = None,
    fallback: str = "",
    *,
    allow_attached: Optional[bool] = None,
    allow_trailing: bool = True,
    max_count: Optional[int] = None,
    material_prompt: Optional[str] = None,
    has_forward_material: Optional[bool] = None,
    plugin: Any = None,
) -> Optional[ParsedImageCommand]:
    """Return cached current-turn :class:`ParsedImageCommand` for ``event``.

    Never performs I/O and never parses quoted/forward text for controls.
    Returns ``None`` when ``event`` is ``None`` or (without an explicit
    ``command``) when the event carries no recognized image command and no
    previously cached parse.
    """
    if event is None:
        return None
    cache: Dict[Any, ParsedImageCommand] = {}
    try:
        existing = getattr(event, CACHED_IMAGE_COMMAND_ATTR, None)
        if isinstance(existing, dict):
            cache = existing
        elif isinstance(existing, ParsedImageCommand) and command is None:
            return existing
    except Exception:
        pass

    names: Tuple[str, ...]
    if command is not None:
        names = (command,) if isinstance(command, str) else tuple(command)
    else:
        names = _infer_command_names(event)
        if not names:
            for value in cache.values():
                if isinstance(value, ParsedImageCommand):
                    return value
            return None
        for cached_key in cache:
            if isinstance(cached_key, tuple) and names[0].lower() in cached_key:
                if material_prompt is None and has_forward_material is None and not fallback:
                    return cache[cached_key]

    key = tuple(str(name).lower() for name in names)
    if material_prompt is None and has_forward_material is None and key in cache and not fallback:
        return cache[key]

    if max_count is None:
        max_count = 1000
        if plugin is not None:
            try:
                max_count = int(plugin.config.image_max_batch_count)
            except Exception:
                pass

    allow_attached_flag = (
        bool(allow_attached)
        if allow_attached is not None
        else any(name.lower() == "看看cos" for name in names)
    )
    inline_raw = _command_inline_text(event, names, fallback)
    inline = _clean_generation_prompt_mentions(inline_raw)
    quote_raw = extract_quote_text(event)
    quote_clean = _clean_generation_prompt_mentions(clean_quoted_material_prompt(quote_raw))

    material = material_prompt
    is_forward = bool(has_forward_material)
    if material is None:
        try:
            from .forward_materials import cached_forward_materials

            fwd = cached_forward_materials(event)
            if fwd is not None and (getattr(fwd, "is_forward", False) or getattr(fwd, "messages", None)):
                fwd_text = "\n\n".join(m.text for m in fwd.messages if m.text).strip()
                if fwd_text and getattr(fwd, "is_forward", False):
                    material = fwd_text
                    is_forward = True
        except Exception:
            pass
        if material is None:
            material = quote_clean
            is_forward = False
    material_clean = _clean_generation_prompt_mentions(
        _strip_quoted_generation_options(str(material or "").strip())
    )

    parsed = build_parsed_image_command(
        inline or fallback.strip(),
        material_clean,
        int(max_count),
        allow_attached=allow_attached_flag,
        allow_trailing=allow_trailing,
        has_forward_material=is_forward,
    )
    try:
        cache[key] = parsed
        setattr(event, CACHED_IMAGE_COMMAND_ATTR, cache)
    except Exception:
        pass
    return parsed


class ImagePromptService:
    """Own command parsing while keeping plugin state and hooks injectable."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def image_parser_defaults(self) -> Tuple[str, str]:
        config = self.plugin.config
        aspect = str(config.image_default_aspect_ratio or "9:16").strip() or "9:16"
        resolution = str(config.image_default_resolution or "自动").strip() or "自动"
        return aspect, resolution

    def normalize_count(self, count: Any) -> int:
        return normalize_count(count, self.plugin.config.image_max_batch_count)

    def parse_count_token(self, token: str) -> int:
        return parse_count_token(token)

    def split_attached_count_token(self, token: str) -> Tuple[str, int]:
        return split_attached_count_token(token)

    def command_tokens_for_count(self, text: str) -> List[str]:
        return command_tokens_for_count(text)

    def extract_command_count(
        self,
        text: str,
        *,
        allow_attached: bool = False,
        allow_trailing: bool = False,
        allow_legacy: bool = True,
    ) -> Tuple[str, int]:
        return extract_command_count(
            text,
            self.plugin.config.image_max_batch_count,
            allow_attached=allow_attached,
            allow_trailing=allow_trailing,
            allow_legacy=allow_legacy,
        )

    def extract_model_option(self, text: str) -> Tuple[str, str]:
        """Strip a ``-model`` option from a generation command."""
        return extract_model_option(text)

    def cached_image_command(
        self,
        event: Any,
        command: Any = None,
        fallback: str = "",
        **kwargs: Any,
    ) -> Optional[ParsedImageCommand]:
        """Return current-turn parsed command controls, never from material."""
        config = getattr(self.plugin, "config", None)
        max_count = getattr(config, "image_max_batch_count", None)
        if max_count is not None:
            kwargs.setdefault("max_count", max_count)
        return cached_image_command(event, command, fallback, **kwargs)

    def typed_prompt_body(self, text: str) -> str:
        """Return only the prompt content the user typed themselves."""
        return typed_prompt_body(text)

    def render_command_template(self, text: str) -> Tuple[str, Dict[str, str], bool, List[str]]:
        """Render known variables without consuming provider-specific options."""
        cleaned, values, randomize = extract_template_options(text)
        rendered = self.plugin.render_creative_prompt(
            cleaned,
            {
                "template_values": values,
                "template_randomize": randomize,
            },
        )
        return (
            str(rendered.get("prompt") or cleaned).strip(),
            {str(key): str(value) for key, value in values.items()},
            bool(randomize),
            [str(item) for item in (rendered.get("unresolved") or []) if str(item).strip()],
        )

    def parse_prompt_options(
        self,
        text: str,
        aspect_ratio: str = "",
        resolution: str = "",
    ) -> Tuple[str, str, str]:
        default_aspect, default_resolution = self.image_parser_defaults()
        from ..studio.studio import prompt_owns_staging

        return parse_prompt_options(
            text,
            aspect_ratio,
            resolution,
            default_aspect_ratio=default_aspect,
            default_resolution=default_resolution,
            preserve_whitespace=prompt_owns_staging(text),
        )

    def resolve_image_preset(
        self,
        prompt: str,
        aspect_ratio: str = "",
        resolution: str = "",
    ) -> Tuple[str, str, str, str, str]:
        default_aspect, default_resolution = self.image_parser_defaults()
        return resolve_image_preset(
            prompt,
            aspect_ratio,
            resolution,
            presets=self.plugin.presets,
            default_aspect_ratio=default_aspect,
            default_resolution=default_resolution,
        )

    def group_aspect_ratio(
        self, request: str, expanded: str, *, aspect_ratio: str = "", preset_name: str = ""
    ) -> str:
        """Read explicit choices without resolving (and redrawing) a preset."""
        presets = getattr(self.plugin, "presets", None)
        preset = dict(presets.list()).get(preset_name) if presets and preset_name else None
        aspect = requested_group_aspect_ratio(expanded, str(getattr(preset, "aspect_ratio", "") or ""))
        return requested_group_aspect_ratio(request, aspect_ratio or aspect)

    def expand_user_text_with_preset(self, raw_text: str) -> Tuple[str, str, str, str]:
        default_aspect, default_resolution = self.image_parser_defaults()
        return expand_user_text_with_preset(
            raw_text,
            presets=self.plugin.presets,
            default_aspect_ratio=default_aspect,
            default_resolution=default_resolution,
        )

    def expand_cos_user_text_with_preset(self, raw_text: str) -> Tuple[str, str, str, str]:
        default_aspect, default_resolution = self.image_parser_defaults()
        return expand_cos_user_text_with_preset(
            raw_text,
            presets=_CosPresetResolver(self.plugin.presets),
            default_aspect_ratio=default_aspect,
            default_resolution=default_resolution,
        )

    def expand_cos_special_preset_variants(
        self,
        raw_text: str,
        count: int,
    ) -> Tuple[List[str], str, str, str]:
        """Expand all fixed and dynamic COS references for every batch shot."""
        return self.expand_dynamic_preset_variants(raw_text, count, cos=True)

    def expand_dynamic_preset_variants(
        self,
        raw_text: str,
        count: int,
        *,
        cos: bool = False,
    ) -> Tuple[List[str], str, str, str]:
        """Expand the full original combination independently for every shot."""
        text = str(raw_text or "").strip()
        if not text or count <= 0:
            return [], "", "", ""

        from ..studio.studio import dynamic_prompt_preset_groups

        aliases = [alias for alias, choices in dynamic_prompt_preset_groups() if choices]
        if not preset_reference_pattern(aliases).search(text):
            return [], "", "", ""

        presets = _CosPresetResolver(self.plugin.presets) if cos else self.plugin.presets
        default_aspect, default_resolution = self.image_parser_defaults()
        variants: List[str] = []
        first_aspect = ""
        first_resolution = ""
        first_name = ""
        for index in range(max(1, int(count))):
            expanded, aspect, resolution, name = expand_user_text_with_preset(
                text,
                presets=presets,
                default_aspect_ratio=default_aspect,
                default_resolution=default_resolution,
            )
            variants.append(expanded)
            if index == 0:
                first_aspect, first_resolution, first_name = aspect, resolution, name
        return variants, first_aspect, first_resolution, first_name

    def normalize_preset_input(self, text: str) -> str:
        return normalize_preset_input(text)

    def split_preset_command(self, text: str) -> Tuple[str, str]:
        return split_preset_command(text)
