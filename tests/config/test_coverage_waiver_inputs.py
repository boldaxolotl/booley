"""Boundary tests for coverage-waiver configuration and path rules."""

from __future__ import annotations

import unicodedata

import pytest

from booley.config.coverage_waiver_inputs import (
    is_safe_relative_posix,
    is_sha256,
    parse_coverage_waiver_config,
)

_DIGEST = "sha256:" + "a" * 64


def _waivers(**keys: object) -> dict[str, object]:
    return {"coverage": {"waivers": keys}}


def test_parse_optional_and_valid_coverage_waiver_config() -> None:
    assert parse_coverage_waiver_config({}) is None

    parsed = parse_coverage_waiver_config(
        _waivers(anchor="project_data_repository", directory="coverage-waivers")
    )

    assert parsed is not None
    assert parsed.anchor == "project_data_repository"
    assert parsed.directory == "coverage-waivers"


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"coverage": []}, "coverage must be a mapping"),
        ({"coverage": {"bogus": 1}}, r"\[coverage\] has unknown key\(s\): bogus"),
        ({"coverage": {"waivers": []}}, "requires anchor and directory"),
        (_waivers(anchor="rtl_repository"), "requires anchor and directory"),
        (
            _waivers(anchor="rtl_repository", directory="waivers", extra=True),
            "requires anchor and directory",
        ),
        (_waivers(anchor="elsewhere", directory="waivers"), "anchor is invalid"),
        (_waivers(anchor="rtl_repository", directory="../waivers"), "safe relative POSIX path"),
        (_waivers(anchor="rtl_repository", directory="."), "safe relative POSIX path"),
    ],
)
def test_parse_rejects_invalid_coverage_waiver_config(
    config: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse_coverage_waiver_config(config)


@pytest.mark.parametrize(
    "value",
    [
        *("", ".", "/waivers", "C:/waivers", "a\\b", "a/../b", "a/./b", "a//b", "a\0b"),
        unicodedata.normalize("NFD", "café/waivers"),
    ],
)
def test_safe_relative_posix_rejects_unsafe_identifiers(value: str) -> None:
    assert not is_safe_relative_posix(value)
    assert is_safe_relative_posix("café/waivers")


def test_is_sha256_accepts_only_lowercase_hex_digests() -> None:
    assert is_sha256(_DIGEST)
    assert not is_sha256("sha256:not-a-digest")
    assert not is_sha256("sha256:" + "A" * 64)
