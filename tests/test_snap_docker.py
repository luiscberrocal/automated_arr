"""Snap Docker detection and the host folders it can and cannot see."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from arr_installer.system import snap_docker
from arr_installer.system.snap_docker import (
    default_host_dir,
    ensure_snap_docker_can_see,
    snap_docker_path_problems,
    snap_path_problem,
    validate_host_dir,
)

# The conftest makes snap_docker_path() return None; the real function is kept here.
REAL_SNAP_DOCKER_PATH = snap_docker.snap_docker_path


@pytest.fixture
def snap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snap_docker, "snap_docker_path", lambda: "/snap/bin/docker")


@pytest.mark.parametrize(
    ("which", "realpath", "expected"),
    [
        (None, None, None),
        ("/usr/bin/docker", "/usr/bin/docker", None),
        ("/snap/bin/docker", "/usr/bin/snap", "/snap/bin/docker"),
        ("/usr/local/bin/docker", "/snap/docker/3681/bin/docker", "/usr/local/bin/docker"),
        ("/usr/local/bin/docker", "/usr/bin/snap", "/usr/local/bin/docker"),
    ],
)
def test_snap_docker_path(
    monkeypatch: pytest.MonkeyPatch, which: str | None, realpath: str | None, expected: str | None
) -> None:
    monkeypatch.setattr(snap_docker.shutil, "which", lambda name: which)
    monkeypatch.setattr(snap_docker.os.path, "realpath", lambda p: realpath)
    assert REAL_SNAP_DOCKER_PATH() == expected


@pytest.mark.parametrize(
    "path",
    [
        "/home/alice/arr-stack",
        "/home/alice/projects/arr/secrets/.gluetun.env",  # hidden below the top level is fine
        "/home/alice",
        "/media/alice/usb/media",
        "/mnt/media",
    ],
)
def test_snap_visible_paths(path: str) -> None:
    assert snap_path_problem(path) is None


@pytest.mark.parametrize(
    ("path", "fragment"),
    [
        ("/srv/media", "outside /home, /media, /mnt"),
        ("/opt/arr-stack", "outside"),
        ("/etc/arr-stack/.gluetun.env", "outside"),
        ("/homework/x", "outside"),
        ("/home/alice/.local/arr", "hidden folder /home/alice/.local"),
    ],
)
def test_snap_invisible_paths(path: str, fragment: str) -> None:
    problem = snap_path_problem(path)
    assert problem is not None and fragment in problem


def test_snap_path_follows_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snap_docker.os.path, "realpath", lambda p: "/srv/media")
    assert snap_path_problem("/home/alice/media") is not None


def test_problems_empty_without_snap() -> None:
    assert snap_docker_path_problems({"Media folder": "/srv/media"}) == []
    ensure_snap_docker_can_see({"Media folder": "/srv/media"})


@pytest.mark.usefixtures("snap")
def test_ensure_lists_every_problem() -> None:
    paths = {"Stack directory": "/opt/arr-stack", "Media folder": "/srv/media", "ok": "/mnt/x"}
    with pytest.raises(RuntimeError) as excinfo:
        ensure_snap_docker_can_see(paths, hint="Re-run with --stack-dir <folder>.")
    message = str(excinfo.value)
    assert "Stack directory: /opt/arr-stack" in message
    assert "Media folder: /srv/media" in message
    assert "ok:" not in message
    assert message.endswith("Re-run with --stack-dir <folder>.")


def test_validate_host_dir_without_snap() -> None:
    assert validate_host_dir("relative") == "Use an absolute path"
    assert validate_host_dir(" /srv/media ") is True


@pytest.mark.usefixtures("snap")
def test_validate_host_dir_with_snap() -> None:
    assert validate_host_dir("/home/alice/media") is True
    result = validate_host_dir("/srv/media")
    assert isinstance(result, str) and result.startswith("Snap Docker:")


def test_default_host_dir_without_snap() -> None:
    assert default_host_dir(Path("/srv/media"), "media") == Path("/srv/media")


@pytest.mark.usefixtures("snap")
def test_default_host_dir_moves_to_home_with_snap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUDO_USER", "alice")
    monkeypatch.setattr(
        snap_docker.pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=f"/home/{name}")
    )
    assert default_host_dir(Path("/srv/media"), "media") == Path("/home/alice/media")
    assert default_host_dir(Path("/mnt/media"), "media") == Path("/mnt/media")


@pytest.mark.usefixtures("snap")
def test_default_host_dir_unknown_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUDO_USER", "ghost")

    def missing(name: str) -> SimpleNamespace:
        raise KeyError(name)

    monkeypatch.setattr(snap_docker.pwd, "getpwnam", missing)
    assert default_host_dir(Path("/srv/media"), "media") == Path("/srv/media")
