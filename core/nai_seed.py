"""Shared NovelAI seed validation and random fallback."""

from __future__ import annotations

import secrets
from typing import Any, Optional

NAI_SEED_MIN = 0
NAI_SEED_MAX = 2**32 - 1
NAI_SEED_ERROR = f"种子参数必须是 {NAI_SEED_MIN} 到 {NAI_SEED_MAX} 之间的整数。"


def normalize_nai_seed(value: Any) -> Optional[int]:
    """Return a validated NovelAI seed, or ``None`` when no value was given."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(NAI_SEED_ERROR)
    text = str(value).strip()
    if not text:
        return None
    if not text.isascii() or not text.isdigit():
        raise ValueError(NAI_SEED_ERROR)
    seed = int(text, 10)
    if not NAI_SEED_MIN <= seed <= NAI_SEED_MAX:
        raise ValueError(NAI_SEED_ERROR)
    return seed


def random_nai_seed() -> int:
    """Generate a fresh seed accepted by the NovelAI image APIs."""
    return secrets.randbelow(NAI_SEED_MAX + 1)
