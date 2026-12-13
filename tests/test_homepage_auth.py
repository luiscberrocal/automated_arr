"""Tests for the Homepage dashboard login (Caddy basic auth in front of Homepage)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import bcrypt
import pytest
from arr_installer import cli
from arr_installer.configurators.homepage_auth import (
    caddyfile_username,
    default_homepage_username,
    render_caddyfile,
    validate_homepage_password,
    validate_homepage_username,
    write_homepage_auth,
)
from arr_installer.ui import wizard
from rich.console import Console

from tests.factories import RuntimeSecretsFactory, StackStateFactory, SystemInfoFactory
from tests.test_wizard import Script, script  # noqa: F401  (fixture)

QUIET = Console(quiet=True)


def _hash_in(caddyfile: Path) -> str:
    for line in caddyfile.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("$2"):
            return parts[1]
    raise AssertionError("no bcrypt hash in Caddyfile")


# ---------- validation


def test_default_username_avoids_admin_user() -> None:
    assert default_homepage_username("admin") == "dashboard"
    assert default_homepage_username("Dashboard") == "homepage"


@pytest.mark.parametrize(
    ("username", "ok"),
    [("dashboard", True), ("", False), ("ADMIN", False), ("has space", False), ("a{b", False)],
)
def test_validate_username(username: str, ok: bool) -> None:
    assert (validate_homepage_username(username, "admin") is None) is ok


def test_validate_password_rejects_short_and_admin_password() -> None:
    assert validate_homepage_password("short", "") is not None
    assert validate_homepage_password("S3cretPassw0rd!", "S3cretPassw0rd!") is not None
    assert validate_homepage_password("an0ther-passw0rd", "S3cretPassw0rd!") is None
    # Unknown admin password (re-run keeping it): only the length is checked.
    assert validate_homepage_password("an0ther-passw0rd", "") is None


def test_caddyfile_proxies_homepage_behind_basic_auth(tmp_path: Path) -> None:
    content = render_caddyfile("dashboard", "$2b$12$hash")
    assert ":3000 {" in content
    assert "\t\tdashboard $2b$12$hash\n" in content
    assert "reverse_proxy homepage:3000" in content
    path = tmp_path / "Caddyfile"
    path.write_text(content, encoding="utf-8")
    assert caddyfile_username(path) == "dashboard"
    assert caddyfile_username(tmp_path / "missing") is None


# ---------- write_homepage_auth


def test_writes_hashed_password_root_only(tmp_path: Path) -> None:
    caddyfile = tmp_path / "homepage-auth" / "Caddyfile"
    pw_file = tmp_path / "secrets" / ".homepage_password"
    state = StackStateFactory(apps=["homepage"], homepage_username="dashboard")
    secrets = RuntimeSecretsFactory(homepage_password="dash-Passw0rd")

    write_homepage_auth(state, secrets, QUIET, caddyfile=caddyfile, password_file=pw_file)

    assert caddyfile_username(caddyfile) == "dashboard"
    assert bcrypt.checkpw(b"dash-Passw0rd", _hash_in(caddyfile).encode())
    assert "dash-Passw0rd" not in caddyfile.read_text(encoding="utf-8")
    assert caddyfile.stat().st_mode & 0o777 == 0o600
    assert not pw_file.exists()


def test_keeps_saved_login_without_new_password(tmp_path: Path) -> None:
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(render_caddyfile("dashboard", "$2b$12$saved"), encoding="utf-8")
    state = StackStateFactory(apps=["homepage"], homepage_username="dashboard")

    write_homepage_auth(
        state, RuntimeSecretsFactory(), QUIET, caddyfile=caddyfile, password_file=tmp_path / "pw"
    )

    assert _hash_in(caddyfile) == "$2b$12$saved"
    assert not (tmp_path / "pw").exists()


def test_generates_password_when_none_given(tmp_path: Path) -> None:
    caddyfile = tmp_path / "Caddyfile"
    pw_file = tmp_path / "secrets" / ".homepage_password"
    state = StackStateFactory(apps=["homepage"], homepage_username="dashboard")

    write_homepage_auth(
        state, RuntimeSecretsFactory(), QUIET, caddyfile=caddyfile, password_file=pw_file
    )

    generated = pw_file.read_text(encoding="utf-8").strip()
    assert len(generated) >= 16
    assert pw_file.stat().st_mode & 0o777 == 0o600
    assert bcrypt.checkpw(generated.encode(), _hash_in(caddyfile).encode())


@pytest.mark.parametrize(
    ("username", "password"),
    [("admin", "dash-Passw0rd"), ("dashboard", "S3cretPassw0rd!")],
)
def test_refuses_admin_credentials(tmp_path: Path, username: str, password: str) -> None:
    state = StackStateFactory(apps=["homepage"], admin_username="admin", homepage_username=username)
    secrets = RuntimeSecretsFactory(homepage_password=password)
    with pytest.raises(RuntimeError, match="different"):
        write_homepage_auth(
            state, secrets, QUIET, caddyfile=tmp_path / "C", password_file=tmp_path / "p"
        )
    assert not (tmp_path / "C").exists()


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    state = StackStateFactory(apps=["homepage"], homepage_username="dashboard")
    write_homepage_auth(
        state,
        RuntimeSecretsFactory(homepage_password="dash-Passw0rd"),
        QUIET,
        caddyfile=tmp_path / "C",
        password_file=tmp_path / "p",
        dry_run=True,
    )
    assert not (tmp_path / "C").exists()


# ---------- wizard prompt


def test_wizard_asks_for_separate_dashboard_login(script: Script, tmp_path: Path) -> None:  # noqa: F811
    script.answer("Homepage dashboard password", "dash-Passw0rd", "dash-Passw0rd")
    secrets = RuntimeSecretsFactory()
    user = wizard._prompt_homepage_credentials(
        None, ["homepage"], secrets, "admin", caddyfile=tmp_path / "missing"
    )
    assert user == "dashboard"
    assert secrets.homepage_password == "dash-Passw0rd"
    prompt = next(p for p in script.asked if "dashboard password" in p.message)
    assert prompt.kwargs["validate"]("S3cretPassw0rd!") != True  # noqa: E712
    name_prompt = next(p for p in script.asked if "dashboard username" in p.message)
    assert name_prompt.kwargs["validate"]("admin") != True  # noqa: E712


def test_wizard_can_keep_saved_login(script: Script, tmp_path: Path) -> None:  # noqa: F811
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(render_caddyfile("viewer", "$2b$12$saved"), encoding="utf-8")
    existing = StackStateFactory(apps=["homepage"], homepage_username="viewer")
    secrets = RuntimeSecretsFactory()
    user = wizard._prompt_homepage_credentials(
        existing, ["homepage"], secrets, "admin", caddyfile=caddyfile
    )
    assert user == "viewer"
    assert secrets.homepage_password == ""
    assert not script.was_asked("dashboard password")


def test_wizard_skips_without_homepage(script: Script, tmp_path: Path) -> None:  # noqa: F811
    wizard._prompt_homepage_credentials(
        None, ["radarr"], RuntimeSecretsFactory(), "admin", caddyfile=tmp_path / "C"
    )
    assert script.asked == []


# ---------- unattended config


def _load(tmp_path: Path, data: dict[str, Any], existing=None):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return cli._load_non_interactive(path, existing, SystemInfoFactory())


def test_config_file_reads_dashboard_login(tmp_path: Path) -> None:
    result = _load(
        tmp_path,
        {
            "apps": ["homepage"],
            "secrets": {"homepage_username": "viewer", "homepage_password": "dash-Passw0rd"},
        },
    )
    assert result.state.homepage_username == "viewer"
    assert result.secrets.homepage_password == "dash-Passw0rd"


def test_config_file_defaults_dashboard_user(tmp_path: Path) -> None:
    result = _load(tmp_path, {"apps": ["homepage"], "secrets": {"admin_username": "dashboard"}})
    assert result.state.homepage_username == "homepage"
    existing = StackStateFactory(homepage_username="viewer")
    assert _load(tmp_path, {"apps": ["homepage"]}, existing).state.homepage_username == "viewer"
