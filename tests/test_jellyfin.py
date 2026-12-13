"""Jellyfin configurator: library selection, API key handling and failure paths."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from arr_installer.configurators import jellyfin
from arr_installer.configurators.jellyfin import (
    _desired_libraries,
    _ensure_persistent_api_key,
    _load_api_key,
    _save_api_key,
    _update_password_with_api_key,
    configure_jellyfin,
)
from arr_installer.models import RuntimeSecrets, StackState
from rich.console import Console

BASE = "http://jf"
Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _recording_console() -> Console:
    return Console(record=True, width=200)


# ---------------------------------------------------------------- _desired_libraries


@pytest.mark.parametrize(
    ("apps", "expected"),
    [
        (["radarr"], ["Movies"]),
        (["sonarr"], ["TV Shows"]),
        (["lidarr"], ["Music"]),
        (["sonarr", "lidarr"], ["TV Shows", "Music"]),
        # Standalone Jellyfin still gets Movies and TV Shows
        ([], ["Movies", "TV Shows"]),
        (["jellyfin", "qbittorrent"], ["Movies", "TV Shows"]),
    ],
)
def test_desired_libraries_follow_enabled_apps(apps: list[str], expected: list[str]) -> None:
    assert [name for name, _, _ in _desired_libraries(apps)] == expected


def test_desired_libraries_use_container_media_paths() -> None:
    assert _desired_libraries(["radarr", "sonarr", "lidarr"]) == [
        ("Movies", "movies", "/data/media/movies"),
        ("TV Shows", "tvshows", "/data/media/tv"),
        ("Music", "music", "/data/media/music"),
    ]


# ---------------------------------------------------------------- API key file


def test_save_api_key_is_root_only_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / ".jellyfin_apikey"
    _save_api_key("  abc123 \n", path)
    assert path.read_text(encoding="utf-8") == "abc123\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not path.with_suffix(".tmp").exists()
    assert _load_api_key(path) == "abc123"


def test_save_api_key_tolerates_chmod_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(self: Path, mode: int) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "chmod", deny)
    path = tmp_path / "key"
    _save_api_key("k", path)
    assert path.read_text(encoding="utf-8") == "k\n"


def test_load_api_key_missing_or_blank_is_none(tmp_path: Path) -> None:
    path = tmp_path / "key"
    assert _load_api_key(path) is None
    path.write_text("  \n", encoding="utf-8")
    assert _load_api_key(path) is None


# ---------------------------------------------------------------- _ensure_persistent_api_key


def test_existing_api_key_is_reused_without_creating(tmp_path: Path) -> None:
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
        return httpx.Response(
            200, json={"Items": [{"AppName": "arr-installer", "AccessToken": "kept"}]}
        )

    key_file = tmp_path / "key"
    with _client(handler) as http:
        assert _ensure_persistent_api_key(http, BASE, {}, key_file) == "kept"
    assert posts == []
    assert _load_api_key(key_file) == "kept"


@pytest.mark.parametrize(
    "responses",
    [
        # listing keys fails
        {("GET", 1): 500},
        # creating the key fails
        {("POST", 1): 500},
        # re-listing after creation fails
        {("GET", 2): 500},
    ],
)
def test_api_key_creation_failures_return_none(
    tmp_path: Path, responses: dict[tuple[str, int], int]
) -> None:
    counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        counts[request.method] = counts.get(request.method, 0) + 1
        status = responses.get((request.method, counts[request.method]))
        if status:
            return httpx.Response(status)
        if request.method == "POST":
            return httpx.Response(204)
        return httpx.Response(200, json={"Items": []})

    key_file = tmp_path / "key"
    with _client(handler) as http:
        assert _ensure_persistent_api_key(http, BASE, {}, key_file) is None
    assert not key_file.exists()


def test_api_key_without_token_is_not_saved(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200)
        return httpx.Response(200, json={"Items": [{"AppName": "arr-installer"}]})

    key_file = tmp_path / "key"
    with _client(handler) as http:
        assert _ensure_persistent_api_key(http, BASE, {}, key_file) is None
    assert not key_file.exists()


# ---------------------------------------------------------------- _update_password_with_api_key


def _password_handler(
    users: list[dict[str, Any]] | None, updated: list[str], *, users_status: int = 200
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Users":
            return httpx.Response(users_status, json=users)
        updated.append(request.url.params["userId"])
        return httpx.Response(204)

    return handler


@pytest.mark.parametrize(
    ("username", "expected_id"),
    [
        ("Alice", "u2"),  # case-insensitive name match
        ("nobody", "u3"),  # falls back to the administrator
    ],
)
def test_password_update_targets_matching_user_or_admin(username: str, expected_id: str) -> None:
    users = [
        {"Id": "u1", "Name": "guest", "Policy": {"IsAdministrator": False}},
        {"Id": "u2", "Name": "alice"},
        {"Id": "u3", "Name": "root", "Policy": {"IsAdministrator": True}},
    ]
    updated: list[str] = []
    with _client(_password_handler(users, updated)) as http:
        assert _update_password_with_api_key(http, BASE, {}, username, "pw") is True
    assert updated == [expected_id]


def test_password_update_falls_back_to_first_user_without_admin() -> None:
    updated: list[str] = []
    users = [{"Id": "first", "Name": "x"}, {"Id": "second", "Name": "y"}]
    with _client(_password_handler(users, updated)) as http:
        assert _update_password_with_api_key(http, BASE, {}, "nobody", "pw") is True
    assert updated == ["first"]


@pytest.mark.parametrize(("users", "status"), [(None, 401), ([], 200)])
def test_password_update_without_users_fails(users: list[Any] | None, status: int) -> None:
    updated: list[str] = []
    with _client(_password_handler(users, updated, users_status=status)) as http:
        assert _update_password_with_api_key(http, BASE, {}, "admin", "pw") is False
    assert updated == []


# ---------------------------------------------------------------- configure_jellyfin


class FakeJellyfin:
    """Scriptable Jellyfin server; tweak attributes to steer a scenario."""

    def __init__(self) -> None:
        self.wizard_done = True
        self.auth_status = 200
        self.users_status_for_key = 200
        self.virtual_folders: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.created_libs: list[str] = []
        self.pw_updates: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.paths.append(f"{method} {path}")
        if path == "/System/Info/Public":
            return httpx.Response(200, json={"StartupWizardCompleted": self.wizard_done})
        if path == "/Users/AuthenticateByName":
            return httpx.Response(self.auth_status, json={"AccessToken": "session"})
        if path == "/Auth/Keys" and method == "GET":
            return httpx.Response(
                200, json={"Items": [{"AppName": "arr-installer", "AccessToken": "newkey"}]}
            )
        if path == "/Users" and method == "GET":
            return httpx.Response(
                self.users_status_for_key,
                json=[{"Id": "u1", "Name": "admin", "Policy": {"IsAdministrator": True}}],
            )
        if path == "/Users/Password":
            self.pw_updates.append(json.loads(request.content))
            return httpx.Response(204)
        if path == "/Library/VirtualFolders" and method == "GET":
            return httpx.Response(200, json=self.virtual_folders)
        if path == "/Library/VirtualFolders" and method == "POST":
            self.created_libs.append(request.url.params["name"])
            return httpx.Response(204)
        return httpx.Response(204)


def _run(
    server: FakeJellyfin,
    tmp_path: Path,
    *,
    apps: list[str] | None = None,
    secrets: RuntimeSecrets | None = None,
    console: Console | None = None,
) -> bool:
    return configure_jellyfin(
        StackState(apps=apps or ["radarr", "sonarr"]),
        secrets or RuntimeSecrets(admin_username="admin", admin_password="pw"),
        console=console or Console(quiet=True),
        base_url=BASE,
        api_key_file=tmp_path / "key",
        client=_client(server),
        skip_wait=True,
    )


def test_wizard_pending_without_password_asks_for_manual_setup(tmp_path: Path) -> None:
    server = FakeJellyfin()
    server.wizard_done = False
    console = _recording_console()
    ok = _run(server, tmp_path, secrets=RuntimeSecrets(admin_password=""), console=console)
    assert ok is False
    assert "complete the Jellyfin wizard" in console.export_text()
    assert not any("/Startup" in p for p in server.paths)


def test_initialized_without_password_preserves_config(tmp_path: Path) -> None:
    server = FakeJellyfin()
    console = _recording_console()
    ok = _run(server, tmp_path, secrets=RuntimeSecrets(admin_password=""), console=console)
    assert ok is True
    assert "preserving existing config" in console.export_text()
    assert server.created_libs == []


def test_wrong_credentials_on_initialized_server_fail(tmp_path: Path) -> None:
    server = FakeJellyfin()
    server.auth_status = 401
    console = _recording_console()
    assert _run(server, tmp_path, console=console) is False
    assert "different credentials" in console.export_text()


def test_stale_saved_key_falls_back_to_password_login(tmp_path: Path) -> None:
    (tmp_path / "key").write_text("revoked\n", encoding="utf-8")
    server = FakeJellyfin()
    server.users_status_for_key = 401
    assert _run(server, tmp_path) is True
    assert "POST /Users/AuthenticateByName" in server.paths
    assert server.pw_updates == []
    # A fresh key replaces the revoked one
    assert _load_api_key(tmp_path / "key") == "newkey"


def test_existing_library_paths_are_not_recreated(tmp_path: Path) -> None:
    server = FakeJellyfin()
    server.virtual_folders = [{"Name": "Films", "Locations": ["/data/media/movies/"]}, {}]
    console = _recording_console()
    assert _run(server, tmp_path, console=console) is True
    assert server.created_libs == ["TV Shows"]
    assert "libraries added: TV Shows" in console.export_text()


def test_all_libraries_present_reports_verified(tmp_path: Path) -> None:
    server = FakeJellyfin()
    server.virtual_folders = [
        {"Locations": ["/data/media/movies"]},
        {"Locations": ["/data/media/tv"]},
    ]
    console = _recording_console()
    assert _run(server, tmp_path, console=console) is True
    assert server.created_libs == []
    assert "libraries verified" in console.export_text()
    assert "POST /Library/Refresh" in server.paths


def test_saved_key_on_fresh_wizard_does_not_change_password(tmp_path: Path) -> None:
    (tmp_path / "key").write_text("valid\n", encoding="utf-8")
    server = FakeJellyfin()
    server.wizard_done = False
    assert _run(server, tmp_path) is True
    assert server.pw_updates == []
    assert "POST /Users/AuthenticateByName" not in server.paths


def test_waits_for_health_and_closes_its_own_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited: list[str] = []
    monkeypatch.setattr(jellyfin, "wait_for_http", lambda url, timeout: waited.append(url))
    server = FakeJellyfin()
    created: list[httpx.Client] = []
    real_client = httpx.Client

    def make_client(**kwargs: Any) -> httpx.Client:
        client = real_client(transport=httpx.MockTransport(server))
        created.append(client)
        return client

    monkeypatch.setattr(jellyfin.httpx, "Client", make_client)
    ok = configure_jellyfin(
        StackState(apps=["radarr"]),
        RuntimeSecrets(admin_password=""),
        console=Console(quiet=True),
        base_url=BASE,
        api_key_file=tmp_path / "key",
    )
    assert ok is True
    assert waited == [f"{BASE}/health"]
    assert created and created[0].is_closed
