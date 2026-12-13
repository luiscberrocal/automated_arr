"""Support for Docker installed as a snap (Ubuntu's `snap install docker`, common on desktops).

Snap Docker runs confined, with its own view of the filesystem. Checked on Pop!_OS 24.04 with
the docker snap (base core24):

* ``docker compose`` cannot read env files under ``/etc`` (permission denied).
* Bind mounts from ``/srv`` and ``/opt`` show the snap's own empty folders, not the host's,
  so media written there never reaches the host.
* Paths under ``/home`` work, except inside hidden folders directly in a home directory
  (``~/.cache/...``), which the snap's ``home`` interface blocks.
* ``/media`` and ``/mnt`` are shared with the host.

So with snap Docker every host path the stack uses must sit under one of those roots.
"""

from __future__ import annotations

import os
import pwd
import shutil
from collections.abc import Mapping
from pathlib import Path

SNAP_VISIBLE_ROOTS = (Path("/home"), Path("/media"), Path("/mnt"))
SNAP_DOCKER_UNIT = "snap.docker.dockerd.service"
APT_DOCKER_UNIT = "docker.service"


def snap_docker_path() -> str | None:
    """Return the `docker` command's path if it is the snap package, else None."""
    found = shutil.which("docker")
    if not found:
        return None
    # /snap/bin/docker is a symlink to /usr/bin/snap, which dispatches on its own name.
    resolved = os.path.realpath(found)
    if found.startswith("/snap/") or resolved.startswith("/snap/") or resolved == "/usr/bin/snap":
        return found
    return None


def docker_service_unit() -> str:
    """Name of the systemd unit that runs the Docker daemon on this host."""
    return SNAP_DOCKER_UNIT if snap_docker_path() else APT_DOCKER_UNIT


def snap_path_problem(path: str | Path) -> str | None:
    """Explain why snap Docker cannot use ``path`` as a host path, or None if it can."""
    # Resolve symlinks: a link in /home pointing at /srv is still invisible to the snap.
    real = Path(os.path.realpath(path))
    for root in SNAP_VISIBLE_ROOTS:
        if real != root and root not in real.parents:
            continue
        parts = real.relative_to(root).parts
        if root == Path("/home") and len(parts) >= 2 and parts[1].startswith("."):
            return (
                f"{path} is inside the hidden folder /home/{parts[0]}/{parts[1]}, "
                "which snap Docker cannot read"
            )
        return None
    roots = ", ".join(str(r) for r in SNAP_VISIBLE_ROOTS)
    return f"{path} is outside {roots}, the only host folders snap Docker can see"


def snap_docker_path_problems(paths: Mapping[str, str | Path]) -> list[str]:
    """Return one ``"<label>: <problem>"`` line per path snap Docker cannot use.

    Always empty when Docker is not the snap package.
    """
    if snap_docker_path() is None:
        return []
    problems = []
    for label, path in paths.items():
        problem = snap_path_problem(path)
        if problem:
            problems.append(f"{label}: {problem}")
    return problems


def ensure_snap_docker_can_see(paths: Mapping[str, str | Path], *, hint: str = "") -> None:
    """Raise RuntimeError listing every path that snap Docker cannot use."""
    problems = snap_docker_path_problems(paths)
    if not problems:
        return
    lines = "\n".join(f"  • {p}" for p in problems)
    message = (
        f"Docker is installed as a snap ({snap_docker_path()}), which cannot use these "
        f"folders:\n{lines}\nPut them under your home folder (for example /home/<you>/arr-stack) "
        "or /media."
    )
    raise RuntimeError(f"{message} {hint}".rstrip())


def validate_host_dir(value: str) -> bool | str:
    """Wizard validator: an absolute path that snap Docker, if installed, can use."""
    value = value.strip()
    if not value.startswith("/"):
        return "Use an absolute path"
    if snap_docker_path() is None:
        return True
    problem = snap_path_problem(value)
    return f"Snap Docker: {problem}" if problem else True


def default_host_dir(default: Path, name: str) -> Path:
    """``default``, or ``<invoking user's home>/<name>`` when snap Docker cannot use it."""
    if snap_docker_path() is None or snap_path_problem(default) is None:
        return default
    user = os.environ.get("SUDO_USER") or os.environ.get("USER") or ""
    try:
        home = Path(pwd.getpwnam(user).pw_dir)
    except KeyError:
        return default
    return home / name
