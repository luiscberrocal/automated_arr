"""Stack directory resolution, validation, the install pointer file, and the entry point."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from arr_installer import entry
from arr_installer.paths import (
    DEFAULT_STACK_DIR,
    STACK_DIR_ENV_VAR,
    read_stack_dir_pointer,
    resolve_stack_dir,
    validate_stack_dir,
    write_stack_dir_pointer,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/data/arr-stack", Path("/data/arr-stack")),
        ("  /data/arr-stack/  ", Path("/data/arr-stack")),
        ("/data/./x/../arr-stack", Path("/data/arr-stack")),
    ],
)
def test_validate_stack_dir_normalizes(raw: str, expected: Path) -> None:
    assert validate_stack_dir(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "relative/dir", "/", "/data/a\nb", "/a\0b"])
def test_validate_stack_dir_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        validate_stack_dir(raw)


def test_resolve_prefers_env_over_pointer(tmp_path: Path) -> None:
    pointer = tmp_path / "stack_dir"
    pointer.write_text("/from/pointer\n", encoding="utf-8")
    env = {STACK_DIR_ENV_VAR: "/from/env"}
    assert resolve_stack_dir(env, pointer_file=pointer) == Path("/from/env")


def test_resolve_uses_pointer_when_env_blank(tmp_path: Path) -> None:
    pointer = tmp_path / "stack_dir"
    pointer.write_text("/from/pointer\n", encoding="utf-8")
    env = {STACK_DIR_ENV_VAR: "  "}
    assert resolve_stack_dir(env, pointer_file=pointer) == Path("/from/pointer")


def test_resolve_defaults_without_env_or_pointer(tmp_path: Path) -> None:
    assert resolve_stack_dir({}, pointer_file=tmp_path / "missing") == DEFAULT_STACK_DIR


def test_resolve_rejects_invalid_env(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        resolve_stack_dir({STACK_DIR_ENV_VAR: "relative"}, pointer_file=tmp_path / "missing")


def test_invalid_pointer_is_ignored(tmp_path: Path) -> None:
    pointer = tmp_path / "stack_dir"
    pointer.write_text("not-absolute\n", encoding="utf-8")
    assert read_stack_dir_pointer(pointer) is None
    assert resolve_stack_dir({}, pointer_file=pointer) == DEFAULT_STACK_DIR


def test_pointer_round_trip(tmp_path: Path) -> None:
    pointer = tmp_path / "etc" / "stack_dir"
    write_stack_dir_pointer(Path("/data/arr-stack"), pointer)
    assert read_stack_dir_pointer(pointer) == Path("/data/arr-stack")
    assert not pointer.with_suffix(".tmp").exists()


class _FakeCli:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def main(self, argv: list[str]) -> int:
        self.calls.append(argv)
        return 0


@pytest.fixture
def fake_cli(monkeypatch: pytest.MonkeyPatch) -> _FakeCli:
    import arr_installer

    fake: Any = _FakeCli()
    # `from arr_installer import cli` reads the package attribute before sys.modules.
    monkeypatch.setattr(arr_installer, "cli", fake, raising=False)
    monkeypatch.setitem(sys.modules, "arr_installer.cli", fake)
    monkeypatch.delenv(STACK_DIR_ENV_VAR, raising=False)
    return fake


@pytest.mark.parametrize("flag", [["--stack-dir", "/data/arr/"], ["--stack-dir=/data/arr/"]])
def test_entry_exports_stack_dir_before_loading_cli(
    fake_cli: _FakeCli, monkeypatch: pytest.MonkeyPatch, flag: list[str]
) -> None:
    argv = [*flag, "--dry-run"]
    assert entry.main(argv) == 0
    import os

    assert os.environ[STACK_DIR_ENV_VAR] == "/data/arr"
    assert fake_cli.calls == [argv]


def test_entry_leaves_env_alone_without_flag(fake_cli: _FakeCli) -> None:
    import os

    assert entry.main(["--dry-run"]) == 0
    assert STACK_DIR_ENV_VAR not in os.environ


def test_entry_rejects_invalid_stack_dir(
    fake_cli: _FakeCli, capsys: pytest.CaptureFixture[str]
) -> None:
    assert entry.main(["--stack-dir", "relative"]) == 2
    assert fake_cli.calls == []
    assert "absolute path" in capsys.readouterr().err
