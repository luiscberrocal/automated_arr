"""Resolve the stack install directory before any module binds its paths.

This module imports nothing from the package, so the entry point can set
``ARR_STACK_DIR`` from ``--stack-dir`` before ``constants`` is first imported.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

STACK_DIR_ENV_VAR = "ARR_STACK_DIR"
DEFAULT_STACK_DIR = Path("/opt/arr-stack")
# Records the directory of the last successful install, so re-runs find it without the flag.
STACK_DIR_POINTER_FILE = Path("/etc/arr-stack/stack_dir")


def validate_stack_dir(raw: str, *, base: Path | None = None) -> Path:
    """Return `raw` as a normalized absolute path, or raise ValueError.

    A relative `raw` is joined to `base` (normally the current directory). Without
    a `base`, relative paths are rejected. Symlinks are kept as given, not resolved.
    """
    value = raw.strip()
    if not value:
        raise ValueError("The stack directory must not be empty.")
    if any(ch in value for ch in "\n\r\0"):
        raise ValueError("The stack directory must not contain control characters.")
    if value.startswith("~"):
        raise ValueError(
            f"The stack directory {value!r} starts with '~', which is not expanded here "
            "(under sudo it would be root's home). Use an absolute or relative path instead."
        )
    path = Path(value)
    if not path.is_absolute():
        if base is None:
            raise ValueError(f"The stack directory must be an absolute path, got {value!r}.")
        path = base / path
    # normpath keeps a leading "//" (POSIX allows it); collapse it like realpath in install.sh.
    normalized = Path("/" + os.path.normpath(path).lstrip("/"))
    if normalized == Path("/"):
        raise ValueError("The stack directory must not be the filesystem root.")
    return normalized


def read_stack_dir_pointer(pointer_file: Path = STACK_DIR_POINTER_FILE) -> Path | None:
    """Return the directory recorded by the last install, or None if absent or invalid.

    The installer always records an absolute path, so a relative one is treated as invalid.
    """
    try:
        raw = pointer_file.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return validate_stack_dir(raw)
    except ValueError:
        return None


def resolve_stack_dir(
    env: Mapping[str, str] | None = None,
    *,
    pointer_file: Path = STACK_DIR_POINTER_FILE,
) -> Path:
    """Pick the stack directory: ARR_STACK_DIR, then the recorded install, then the default."""
    environ = os.environ if env is None else env
    raw = environ.get(STACK_DIR_ENV_VAR, "")
    if raw.strip():
        return validate_stack_dir(raw, base=Path.cwd())
    return read_stack_dir_pointer(pointer_file) or DEFAULT_STACK_DIR


def write_stack_dir_pointer(
    stack_dir: Path,
    pointer_file: Path = STACK_DIR_POINTER_FILE,
) -> None:
    """Atomically record `stack_dir` so later runs reuse it."""
    pointer_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = pointer_file.with_suffix(".tmp")
    tmp.write_text(f"{stack_dir}\n", encoding="utf-8")
    tmp.replace(pointer_file)
