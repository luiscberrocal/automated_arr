"""Tests for the Recyclarr configurator (config/secrets generation and sync)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from arr_installer.configurators import recyclarr as recyclarr_mod
from arr_installer.configurators.recyclarr import configure_recyclarr
from arr_installer.models import StackState
from rich.console import Console


class _RunCmdRecorder:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self._result = subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=stderr
        )

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((cmd, kwargs))
        return self._result


@pytest.fixture
def chown_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, int, int]]:
    calls: list[tuple[Path, int, int]] = []

    def fake_chown(path: Path, uid: int, gid: int) -> None:
        calls.append((Path(path), uid, gid))

    monkeypatch.setattr(recyclarr_mod.os, "chown", fake_chown)
    return calls


def _console() -> Console:
    return Console(record=True, width=200)


def test_skips_when_no_api_keys(tmp_path: Path) -> None:
    console = _console()
    result = configure_recyclarr(
        StackState(apps=["recyclarr"]),
        radarr_api_key=None,
        sonarr_api_key=None,
        console=console,
        config_dir=tmp_path,
        run_sync=False,
    )
    assert result is False
    assert not (tmp_path / "recyclarr").exists()
    assert "Skipping Recyclarr" in console.export_text()


def test_writes_config_and_secrets_without_sync(
    tmp_path: Path,
    chown_calls: list[tuple[Path, int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _RunCmdRecorder()
    monkeypatch.setattr(recyclarr_mod, "run_cmd", recorder)
    state = StackState(
        apps=["radarr", "sonarr", "recyclarr"],
        puid=1234,
        pgid=5678,
        recyclarr_preset="both",
    )

    result = configure_recyclarr(
        state,
        radarr_api_key="radarr_key",
        sonarr_api_key="sonarr_key",
        console=_console(),
        config_dir=tmp_path,
        run_sync=False,
    )

    assert result is True
    assert recorder.calls == []
    rdir = tmp_path / "recyclarr"
    config_text = (rdir / "recyclarr.yml").read_text(encoding="utf-8")
    assert "radarr:" in config_text and "sonarr:" in config_text
    secrets_text = (rdir / "secrets.yml").read_text(encoding="utf-8")
    assert secrets_text == "radarr_api_key: radarr_key\nsonarr_api_key: sonarr_key\n"
    assert (rdir / "secrets.yml").stat().st_mode & 0o777 == 0o600
    assert chown_calls == [
        (rdir, 1234, 5678),
        (rdir / "recyclarr.yml", 1234, 5678),
        (rdir / "secrets.yml", 1234, 5678),
    ]


@pytest.mark.parametrize(
    ("radarr_key", "sonarr_key", "expected"),
    [
        ("r1", None, "radarr_api_key: r1\n"),
        (None, "s1", "sonarr_api_key: s1\n"),
    ],
)
def test_secrets_include_only_provided_keys(
    tmp_path: Path,
    chown_calls: list[tuple[Path, int, int]],
    radarr_key: str | None,
    sonarr_key: str | None,
    expected: str,
) -> None:
    configure_recyclarr(
        StackState(apps=["radarr", "sonarr", "recyclarr"]),
        radarr_api_key=radarr_key,
        sonarr_api_key=sonarr_key,
        console=_console(),
        config_dir=tmp_path,
        run_sync=False,
    )
    assert (tmp_path / "recyclarr" / "secrets.yml").read_text(encoding="utf-8") == expected


def test_permission_errors_are_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def deny_chown(*_args: Any) -> None:
        raise PermissionError

    def deny_chmod(self: Path, mode: int) -> None:
        raise PermissionError

    monkeypatch.setattr(recyclarr_mod.os, "chown", deny_chown)
    monkeypatch.setattr(Path, "chmod", deny_chmod)

    result = configure_recyclarr(
        StackState(apps=["radarr", "recyclarr"]),
        radarr_api_key="r1",
        sonarr_api_key=None,
        console=_console(),
        config_dir=tmp_path,
        run_sync=False,
    )
    assert result is True
    assert (tmp_path / "recyclarr" / "secrets.yml").exists()


def test_sync_success_runs_docker_compose_exec(
    tmp_path: Path,
    chown_calls: list[tuple[Path, int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _RunCmdRecorder(returncode=0)
    monkeypatch.setattr(recyclarr_mod, "run_cmd", recorder)
    compose_file = tmp_path / "docker-compose.yml"
    console = _console()

    result = configure_recyclarr(
        StackState(apps=["radarr", "recyclarr"], recyclarr_preset="uhd_4k"),
        radarr_api_key="r1",
        sonarr_api_key=None,
        console=console,
        config_dir=tmp_path,
        compose_file=compose_file,
    )

    assert result is True
    assert len(recorder.calls) == 1
    cmd, kwargs = recorder.calls[0]
    assert cmd == [
        "docker",
        "compose",
        "-f",
        str(compose_file),
        "exec",
        "-T",
        "recyclarr",
        "recyclarr",
        "sync",
    ]
    assert kwargs == {"check": False, "capture": True, "timeout": 180}
    output = console.export_text()
    assert "uhd_4k" in output
    assert "Recyclarr synced" in output


def test_sync_failure_reports_output(
    tmp_path: Path,
    chown_calls: list[tuple[Path, int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _RunCmdRecorder(returncode=1, stdout="partial\n", stderr="boom\n")
    monkeypatch.setattr(recyclarr_mod, "run_cmd", recorder)
    console = _console()

    result = configure_recyclarr(
        StackState(apps=["sonarr", "recyclarr"]),
        radarr_api_key=None,
        sonarr_api_key="s1",
        console=console,
        config_dir=tmp_path,
        compose_file=tmp_path / "docker-compose.yml",
    )

    assert result is False
    output = console.export_text()
    assert "returned a warning/error" in output
    assert "partial" in output and "boom" in output
