"""Tests for arr_installer.parsing."""

from __future__ import annotations

import pytest
from arr_installer.parsing import has_parent_segment, is_ascii_digits


@pytest.mark.parametrize(
    ("text", "expected"),
    [("0", True), ("8080", True), ("", False), ("80a", False), (" 80", False), ("-1", False)],
)
def test_is_ascii_digits_accepts_only_ascii_digits(text: str, expected: bool) -> None:
    assert is_ascii_digits(text) is expected


@pytest.mark.parametrize("text", ["²", "¹", "١٢", "５"])
def test_is_ascii_digits_rejects_non_ascii_digits(text: str) -> None:
    assert text.isdigit()  # str.isdigit() says yes, which is the original bug
    assert is_ascii_digits(text) is False


def test_superscript_digit_passes_isdigit_but_crashes_int() -> None:
    # The concrete failure the helper prevents: isdigit() passes, int() raises.
    assert "²".isdigit()
    with pytest.raises(ValueError):
        int("²")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("..", True),
        ("../etc", True),
        ("/a/../b", True),
        (" .. ", True),
        ("", False),
        ("a/b", False),
        ("..a", False),
        ("a..", False),
        ("./a", False),
    ],
)
def test_has_parent_segment(path: str, expected: bool) -> None:
    assert has_parent_segment(path) is expected
