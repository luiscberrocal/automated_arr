"""Shared pytest fixtures: subprocess guard and a scriptable fake `run_cmd`."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest
from arr_installer.system import snap_docker
from hypothesis import settings

from tests.fakes import FakeRunner

# Property tests touch the filesystem, so wall-clock deadlines only add flakiness.
settings.register_profile("default", deadline=None)
# Deeper search, e.g. before a release: `just test --hypothesis-profile=thorough`
settings.register_profile("thorough", deadline=None, max_examples=2000)
settings.load_profile("default")


@pytest.fixture(autouse=True)
def _forbid_real_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if any test reaches a real `subprocess.run` (apt, mount, docker...)."""

    def _guard(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Unexpected real subprocess call in tests: {cmd!r}")

    monkeypatch.setattr(subprocess, "run", _guard)


@pytest.fixture(autouse=True)
def _apt_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Behave as on a host with apt Docker, whatever the machine running the tests has.

    Tests of snap Docker behaviour patch ``snap_docker.snap_docker_path`` themselves.
    """
    monkeypatch.setattr(snap_docker, "snap_docker_path", lambda: None)


@pytest.fixture
def fake_runner() -> FakeRunner:
    return FakeRunner()
