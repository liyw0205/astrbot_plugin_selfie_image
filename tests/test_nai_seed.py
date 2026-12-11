"""NAI seed parsing, validation and command propagation."""

import pytest

from astrbot_plugin_selfie_image.core.nai_seed import (
    NAI_SEED_ERROR,
    normalize_nai_seed,
    random_nai_seed,
)
from astrbot_plugin_selfie_image.nai.commands import extract_nai_seed


@pytest.mark.parametrize("value", [0, 1, 123456789, 2**32 - 1, "42", " 42 "])
def test_normalize_nai_seed_accepts_integer_values(value):
    assert normalize_nai_seed(value) == int(str(value).strip())


@pytest.mark.parametrize("value", [None, "", "   "])
def test_normalize_nai_seed_treats_empty_values_as_unspecified(value):
    assert normalize_nai_seed(value) is None


@pytest.mark.parametrize("value", [True, False, -1, 2**32, "abc", "1.2", "１２"])
def test_normalize_nai_seed_rejects_invalid_values(value):
    with pytest.raises(ValueError, match=NAI_SEED_ERROR):
        normalize_nai_seed(value)


def test_random_nai_seed_stays_in_supported_range():
    for _ in range(32):
        assert 0 <= random_nai_seed() <= 2**32 - 1


@pytest.mark.parametrize(
    "text,expected_prompt,expected_seed",
    [
        ("portrait --seed 123", "portrait", 123),
        ("portrait --seed=123", "portrait", 123),
        ("种子:123 portrait", "portrait", 123),
        ("portrait 种子：123", "portrait", 123),
        ("portrait --seed 1 --seed 2", "portrait", 2),
        ("portrait", "portrait", None),
    ],
)
def test_extract_nai_seed_removes_option_and_keeps_prompt(text, expected_prompt, expected_seed):
    prompt, seed = extract_nai_seed(text)
    assert prompt == expected_prompt
    assert seed == expected_seed


@pytest.mark.parametrize("text", ["portrait --seed", "portrait --seed=", "portrait --seed,", "portrait 种子:"])
def test_extract_nai_seed_rejects_missing_value(text):
    with pytest.raises(ValueError, match="缺少整数"):
        extract_nai_seed(text)
