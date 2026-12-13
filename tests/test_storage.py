"""TRaSH directory provisioning and rsync storage migration tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from arr_installer.constants import TRASH_SUBDIRS
from arr_installer.system import storage as storage_mod
from arr_installer.system.storage import (
    directory_has_files,
    ensure_trash_directories,
    migrate_storage_data,
)
from rich.console import Console

from tests.factories import StackStateFactory, VpnConfigFactory
from tests.fakes import FakeRunner

QUIET = Console(quiet=True)


@pytest.fixture
def stack_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    stack = tmp_path / "opt" / "arr-stack"
    config = stack / "config"
    monkeypatch.setattr(storage_mod, "STACK_DIR", stack)
    monkeypatch.setattr(storage_mod, "CONFIG_DIR", config)
    return stack, config


@pytest.fixture
def chown_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(storage_mod.os, "chown", lambda p, u, g: calls.append((str(p), u, g)))
    return calls


def test_ensure_trash_directories_local(
    stack_dirs: tuple[Path, Path], chown_calls: list[tuple[str, int, int]], tmp_path: Path
) -> None:
    _, config = stack_dirs
    media = tmp_path / "media"
    state = StackStateFactory(
        apps=["radarr", "sonarr"], storage__local_path=str(media), puid=1234, pgid=5678
    )
    ensure_trash_directories(state, QUIET)

    for rel in TRASH_SUBDIRS:
        assert (media / rel).is_dir(), rel
        assert (media / rel).stat().st_mode & 0o777 == 0o775
    assert (config / "radarr").is_dir() and (config / "sonarr").is_dir()
    assert not (config / "gluetun").exists()
    assert all(uid == 1234 and gid == 5678 for _, uid, gid in chown_calls)
    assert str(media) in {p for p, _, _ in chown_calls}


def test_ensure_trash_directories_adds_gluetun_and_local_ssd(
    stack_dirs: tuple[Path, Path], chown_calls: list[tuple[str, int, int]], tmp_path: Path
) -> None:
    _, config = stack_dirs
    incomplete = tmp_path / "ssd" / "incomplete"
    state = StackStateFactory(
        apps=["qbittorrent"],
        vpn=VpnConfigFactory(wireguard=True),
        storage__local_ssd_incomplete=True,
        storage__nas__mount_point=str(tmp_path / "mnt"),
        storage__sabnzbd_local_incomplete_path=str(incomplete),
    )
    ensure_trash_directories(state, QUIET)
    assert (config / "gluetun").is_dir()
    assert incomplete.is_dir()
    assert (tmp_path / "mnt" / "media" / "movies").is_dir()


def test_ensure_trash_directories_dry_run(stack_dirs: tuple[Path, Path], tmp_path: Path) -> None:
    stack, _ = stack_dirs
    state = StackStateFactory(storage__local_path=str(tmp_path / "media"))
    ensure_trash_directories(state, QUIET, dry_run=True)
    assert not stack.exists()
    assert not (tmp_path / "media").exists()


def test_ensure_trash_directories_tolerates_permission_errors(
    stack_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def deny(*args: object) -> None:
        raise PermissionError("root_squash")

    monkeypatch.setattr(storage_mod.os, "chown", deny)
    monkeypatch.setattr(storage_mod.os, "chmod", deny)
    state = StackStateFactory(storage__local_path=str(tmp_path / "media"))
    ensure_trash_directories(state, QUIET)
    assert (tmp_path / "media" / "media" / "tv").is_dir()


# ---------- directory_has_files


def test_directory_has_files(tmp_path: Path) -> None:
    assert not directory_has_files(tmp_path / "missing")
    (tmp_path / "a" / "b").mkdir(parents=True)
    assert not directory_has_files(tmp_path)
    (tmp_path / "a" / "b" / "f.mkv").write_text("x")
    assert directory_has_files(tmp_path)


# ---------- migrate_storage_data


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, fake_runner: FakeRunner) -> FakeRunner:
    monkeypatch.setattr(storage_mod, "run_cmd", fake_runner)
    return fake_runner


@pytest.fixture
def populated(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "old"
    (src / "media" / "movies").mkdir(parents=True)
    (src / "media" / "movies" / "film.mkv").write_text("x")
    return src, tmp_path / "new"


def test_migrate_skip(runner: FakeRunner, populated: tuple[Path, Path]) -> None:
    src, dst = populated
    migrate_storage_data(src, dst, "skip", QUIET)
    assert runner.calls == []


def test_migrate_same_location_is_noop(runner: FakeRunner, populated: tuple[Path, Path]) -> None:
    src, _ = populated
    migrate_storage_data(src, src / "media" / "..", "move", QUIET)
    assert runner.calls == []


def test_migrate_empty_source_is_noop(runner: FakeRunner, tmp_path: Path) -> None:
    migrate_storage_data(tmp_path / "empty", tmp_path / "dst", "copy_keep", QUIET)
    assert runner.calls == []


def test_migrate_copy_keep(runner: FakeRunner, populated: tuple[Path, Path]) -> None:
    src, dst = populated
    migrate_storage_data(src, dst, "copy_keep", QUIET)
    assert runner.calls == [
        ["rsync", "-aH", "--info=progress2", "--no-inc-recursive", f"{src}/", f"{dst}/"]
    ]
    assert dst.is_dir()
    assert (src / "media" / "movies" / "film.mkv").exists()


def test_migrate_move_prunes_empty_source_dirs(
    runner: FakeRunner, populated: tuple[Path, Path]
) -> None:
    src, dst = populated
    # Simulate rsync --remove-source-files having removed the file.
    (src / "media" / "movies" / "film.mkv").unlink()
    (src / "keep").mkdir()
    (src / "keep" / "left.txt").write_text("still here")
    runner.on("rsync", returncode=23)  # partial attribute failure on CIFS is tolerated
    migrate_storage_data(src, dst, "move", QUIET)

    assert "--remove-source-files" in runner.calls[0]
    assert src.is_dir(), "source root itself is kept"
    assert not (src / "media").exists()
    assert (src / "keep" / "left.txt").exists()


def test_migrate_move_rmdir_failure_is_ignored(
    runner: FakeRunner, populated: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = populated
    (src / "media" / "movies" / "film.mkv").unlink()
    (src / "media" / "marker").write_text("keeps the walk non-empty")

    def refuse(self: Path) -> None:
        raise OSError("busy")

    monkeypatch.setattr(Path, "rmdir", refuse)
    migrate_storage_data(src, dst, "move", QUIET)
    assert (src / "media" / "movies").is_dir()


def test_migrate_dry_run(runner: FakeRunner, populated: tuple[Path, Path]) -> None:
    src, dst = populated
    migrate_storage_data(src, dst, "move", QUIET, dry_run=True)
    assert runner.calls == []
    assert not dst.exists()


def test_migrate_rsync_failure_raises(runner: FakeRunner, populated: tuple[Path, Path]) -> None:
    src, dst = populated
    runner.on("rsync", returncode=12)
    with pytest.raises(RuntimeError, match="exit code 12"):
        migrate_storage_data(src, dst, "copy_keep", QUIET)


def test_paths_accept_strings(runner: FakeRunner, populated: tuple[Path, Path]) -> None:
    src, dst = populated
    migrate_storage_data(os.fspath(src), os.fspath(dst), "copy_keep", QUIET)
    assert runner.calls[0][-2:] == [f"{src}/", f"{dst}/"]
