"""Tests for compose file writing, compose up/down, and Recyclarr preset rendering."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from arr_installer.docker import compose as compose_mod
from arr_installer.docker.compose import (
    compose_down,
    compose_up,
    render_compose_yaml,
    render_env_file,
    render_recyclarr_yaml,
    render_stack_justfile,
    write_compose_files,
)
from arr_installer.models import StackState, StorageConfig
from rich.console import Console


@pytest.fixture
def run_cmd_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, Any]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run_cmd(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(compose_mod, "run_cmd", fake_run_cmd)
    return calls


def _console() -> Console:
    return Console(record=True, width=200)


def _state() -> StackState:
    return StackState(
        apps=["radarr", "sonarr"],
        storage=StorageConfig(mode="local", local_path="/srv/media"),
        puid=1001,
        pgid=1002,
        timezone="America/Panama",
    )


# --- render_recyclarr_yaml -------------------------------------------------

RADARR_HD = "d1d67249d3890e49bc12e275d989a7e9"
RADARR_UHD = "64fb5f9858489bdac2af690e27c8f42f"
SONARR_HD = "72dae194fc92bf828f32cde7744e51a1"
SONARR_UHD = "d1498e7d189fbe6c7110ceaabb7473e6"


@pytest.mark.parametrize(
    ("preset", "present", "absent"),
    [
        ("hd_1080p", {RADARR_HD, SONARR_HD}, {RADARR_UHD, SONARR_UHD}),
        ("uhd_4k", {RADARR_UHD, SONARR_UHD}, {RADARR_HD, SONARR_HD}),
    ],
)
def test_recyclarr_single_presets(preset: str, present: set[str], absent: set[str]) -> None:
    text = render_recyclarr_yaml(StackState(apps=["radarr", "sonarr"], recyclarr_preset=preset))
    for trash_id in present:
        assert trash_id in text
    for trash_id in absent:
        assert trash_id not in text
    assert f"# Preset: {preset}" in text


def test_recyclarr_radarr_only_omits_sonarr() -> None:
    text = render_recyclarr_yaml(StackState(apps=["radarr"], recyclarr_preset="both"))
    assert "radarr:" in text
    assert "sonarr:" not in text
    assert "!secret sonarr_api_key" not in text


def test_recyclarr_sonarr_only_omits_radarr() -> None:
    text = render_recyclarr_yaml(StackState(apps=["sonarr"]))
    assert "sonarr:" in text
    assert "radarr:" not in text


# --- render_env_file -------------------------------------------------------


def test_env_file_contents(tmp_path: Path) -> None:
    text = render_env_file(_state(), config_dir=tmp_path / "cfg")
    assert text.splitlines() == [
        "PUID=1001",
        "PGID=1002",
        "TZ=America/Panama",
        f"CONFIG_DIR={tmp_path / 'cfg'}",
        "MEDIA_ROOT=/srv/media",
        "SABNZBD_INCOMPLETE_DIR=/opt/arr-stack/incomplete",
    ]
    assert text.endswith("\n")


# --- write_compose_files ---------------------------------------------------


def test_write_compose_files_writes_both(tmp_path: Path) -> None:
    compose_path = tmp_path / "stack" / "docker-compose.yml"
    env_path = tmp_path / "stack" / ".env"
    console = _console()

    write_compose_files(_state(), console, compose_path=compose_path, env_path=env_path)

    assert compose_path.read_text(encoding="utf-8") == render_compose_yaml(_state())
    assert set(yaml.safe_load(compose_path.read_text())["services"]) == {"radarr", "sonarr"}
    assert env_path.read_text(encoding="utf-8") == render_env_file(_state())
    justfile = (tmp_path / "stack" / "justfile").read_text(encoding="utf-8")
    assert justfile == render_stack_justfile()
    assert "Generated" in console.export_text()


def test_stack_justfile_has_compose_recipes() -> None:
    text = render_stack_justfile()
    for recipe in ("up *services:", "down:", "restart *services:", "update:", "ps:", "logs"):
        assert f"\n{recipe}" in text
    # just's own {{ }} interpolation must survive Jinja rendering
    assert "{{dc}} up -d --force-recreate --remove-orphans {{services}}" in text
    assert 'dc := "sudo env -u COMPOSE_FILE docker compose -f docker-compose.yml"' in text


def test_write_compose_files_dry_run_writes_nothing(tmp_path: Path) -> None:
    compose_path = tmp_path / "stack" / "docker-compose.yml"
    env_path = tmp_path / "stack" / ".env"
    console = _console()

    write_compose_files(
        _state(), console, compose_path=compose_path, env_path=env_path, dry_run=True
    )

    assert not compose_path.parent.exists()
    output = console.export_text()
    assert "(dry-run) Would write" in output
    assert "justfile" in output


# --- compose_down ----------------------------------------------------------


def test_compose_down_noop_without_compose_file(
    tmp_path: Path, run_cmd_calls: list[tuple[list[str], dict[str, Any]]]
) -> None:
    console = _console()
    compose_down(console, stack_dir=tmp_path)
    assert run_cmd_calls == []
    assert console.export_text() == ""


def test_compose_down_dry_run(
    tmp_path: Path, run_cmd_calls: list[tuple[list[str], dict[str, Any]]]
) -> None:
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    console = _console()
    compose_down(console, stack_dir=tmp_path, dry_run=True)
    assert run_cmd_calls == []
    assert "(dry-run) Would run: docker compose down" in console.export_text()


def test_compose_down_runs_docker(
    tmp_path: Path, run_cmd_calls: list[tuple[list[str], dict[str, Any]]]
) -> None:
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}\n")
    compose_down(_console(), stack_dir=tmp_path)
    assert run_cmd_calls == [
        (["docker", "compose", "-f", str(compose_file), "down"], {"check": False})
    ]


# --- compose_up ------------------------------------------------------------


def test_compose_up_dry_run(
    tmp_path: Path, run_cmd_calls: list[tuple[list[str], dict[str, Any]]]
) -> None:
    console = _console()
    compose_up(console, stack_dir=tmp_path, dry_run=True)
    assert run_cmd_calls == []
    assert "(dry-run)" in console.export_text()


def test_compose_up_pulls_then_starts(
    tmp_path: Path, run_cmd_calls: list[tuple[list[str], dict[str, Any]]]
) -> None:
    compose_file = str(tmp_path / "docker-compose.yml")
    console = _console()
    compose_up(console, stack_dir=tmp_path)
    assert [cmd for cmd, _ in run_cmd_calls] == [
        ["docker", "compose", "-f", compose_file, "pull", "--quiet"],
        ["docker", "compose", "-f", compose_file, "up", "-d", "--remove-orphans"],
    ]
    assert "Containers are up" in console.export_text()


def test_compose_up_without_pull(
    tmp_path: Path, run_cmd_calls: list[tuple[list[str], dict[str, Any]]]
) -> None:
    compose_file = str(tmp_path / "docker-compose.yml")
    compose_up(_console(), stack_dir=tmp_path, pull=False)
    assert [cmd for cmd, _ in run_cmd_calls] == [
        ["docker", "compose", "-f", compose_file, "up", "-d", "--remove-orphans"],
    ]
