"""Small parsing helpers shared by the wizard, CLI and VPN code."""

from __future__ import annotations


def is_ascii_digits(text: str) -> bool:
    """True only for a non-empty string of ASCII ``0``-``9``.

    ``str.isdigit()`` also accepts characters such as ``'²'`` or ``'١'`` that ``int()``
    rejects, so it can pass validation and then crash the code that parses the value.
    """
    return text.isascii() and text.isdigit()
