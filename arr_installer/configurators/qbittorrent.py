"""qBittorrent TRaSH Guides auto-configurator (port 8081, Auto TMM, categories & auth)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from pathlib import Path

import httpx
from rich.console import Console

from arr_installer.configurators.base import wait_for_http
from arr_installer.constants import COMPOSE_FILE, CONFIG_DIR
from arr_installer.docker.vpn import read_gluetun_forwarded_port
from arr_installer.models import RuntimeSecrets
from arr_installer.system.ubuntu import run_cmd

_TEMP_PASS_RE = re.compile(
    r"temporary password is provided for this session:\s*(\S+)",
    re.IGNORECASE,
)


def _extract_temp_password_from_logs(
    container_name: str = "qbittorrent",
    *,
    timeout: float = 30.0,
) -> str | None:
    """Read qBittorrent's first-boot temporary WebUI password from Docker logs."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = run_cmd(
            ["docker", "logs", container_name],
            check=False,
            capture=True,
            timeout=10,
        )
        combined = f"{res.stdout}\n{res.stderr}"
        matches = _TEMP_PASS_RE.findall(combined)
        if matches:
            return matches[-1].strip()
        time.sleep(1.5)
    return None


def _qbt_headers(base_url: str) -> dict[str, str]:
    return {"Origin": base_url, "Referer": f"{base_url}/"}


def _try_login(
    client: httpx.Client,
    base_url: str,
    username: str,
    password: str,
) -> bool:
    resp = client.post(
        f"{base_url}/api/v2/auth/login",
        data={"username": username, "password": password},
        headers=_qbt_headers(base_url),
    )
    # qBittorrent 5.x returns 204 No Content with session cookie; 4.x returns 200 "Ok."
    if resp.status_code == 204:
        return True
    return resp.status_code == 200 and resp.text.strip().lower() == "ok."


def stop_all_torrents(
    username: str,
    passwords: list[str],
    *,
    base_url: str = "http://127.0.0.1:8081",
    client: httpx.Client | None = None,
) -> None:
    """Stop (pause) every torrent, so none resume when qBittorrent restarts off the VPN.

    Tries each password in turn. Stopped torrents stay stopped across restarts until the
    user resumes them. Raises RuntimeError when qBittorrent cannot be reached or logged in.
    """
    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        try:
            logged_in = any(
                _try_login(http, base_url, username, pw) for pw in dict.fromkeys(passwords) if pw
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Could not reach qBittorrent at {base_url}: {exc}") from exc
        if not logged_in:
            raise RuntimeError(
                f"Could not log in to qBittorrent at {base_url} as {username!r} to stop torrents."
            )
        data = {"hashes": "all"}
        headers = _qbt_headers(base_url)
        # qBittorrent 5.x renamed pause → stop; 4.x answers 404 to /stop.
        resp = http.post(f"{base_url}/api/v2/torrents/stop", data=data, headers=headers)
        if resp.status_code == 404:
            resp = http.post(f"{base_url}/api/v2/torrents/pause", data=data, headers=headers)
        resp.raise_for_status()
    finally:
        if own_client:
            http.close()


def generate_qbittorrent_pbkdf2(password: str, *, salt: bytes | None = None) -> str:
    """Generate a qBittorrent-compatible PBKDF2-HMAC-SHA512 password entry."""
    raw_salt = salt if salt is not None else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), raw_salt, 100_000)
    b64_salt = base64.b64encode(raw_salt).decode("ascii")
    b64_hash = base64.b64encode(digest).decode("ascii")
    return f'"@ByteArray({b64_salt}:{b64_hash})"'


def update_qbittorrent_conf_credentials(
    conf_text: str,
    username: str,
    password: str,
    *,
    salt: bytes | None = None,
) -> str:
    """Update WebUI username & PBKDF2 hash in qBittorrent.conf (supports v5 [WebUI] & v4 [Preferences])."""
    hashed = generate_qbittorrent_pbkdf2(password, salt=salt)
    lines = conf_text.splitlines()

    has_webui_section = any(line.strip() == "[WebUI]" for line in lines)
    section_header = "[WebUI]" if has_webui_section else "[Preferences]"
    user_key = "Username" if has_webui_section else r"WebUI\Username"
    pass_key = "Password_PBKDF2" if has_webui_section else r"WebUI\Password_PBKDF2"

    out: list[str] = []
    in_section = False
    found_section = False
    wrote_user = False
    wrote_pass = False

    def _flush_missing() -> None:
        nonlocal wrote_user, wrote_pass
        if not wrote_user:
            out.append(f"{user_key}={username}")
            wrote_user = True
        if not wrote_pass:
            out.append(f"{pass_key}={hashed}")
            wrote_pass = True

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_section:
                _flush_missing()
            in_section = stripped == section_header
            if in_section:
                found_section = True
            out.append(line)
            continue

        if in_section:
            if stripped.startswith(f"{user_key}="):
                out.append(f"{user_key}={username}")
                wrote_user = True
                continue
            if stripped.startswith(f"{pass_key}="):
                out.append(f"{pass_key}={hashed}")
                wrote_pass = True
                continue
        out.append(line)

    if in_section:
        _flush_missing()
    elif not found_section:
        if out and out[-1] != "":
            out.append("")
        out.append(section_header)
        _flush_missing()

    return "\n".join(out) + "\n"


def _reset_credentials_via_conf(
    username: str,
    password: str,
    *,
    config_dir: Path,
    compose_file: Path,
    base_url: str,
    console: Console,
) -> bool:
    """Safely update qBittorrent.conf offline when changing an existing WebUI password."""
    conf_path = config_dir / "qbittorrent" / "qBittorrent" / "qBittorrent.conf"
    if not conf_path.exists():
        return False

    console.print("Updating qBittorrent WebUI credentials via qBittorrent.conf...")
    run_cmd(
        ["docker", "compose", "-f", str(compose_file), "stop", "qbittorrent"],
        check=False,
        capture=True,
        timeout=30,
    )
    stat_info = conf_path.stat()
    updated = update_qbittorrent_conf_credentials(
        conf_path.read_text(encoding="utf-8"),
        username,
        password,
    )
    conf_path.write_text(updated, encoding="utf-8")
    try:
        os.chown(conf_path, stat_info.st_uid, stat_info.st_gid)
    except PermissionError:
        pass

    run_cmd(
        ["docker", "compose", "-f", str(compose_file), "start", "qbittorrent"],
        check=True,
        capture=True,
        timeout=30,
    )
    wait_for_http(f"{base_url}/", timeout=60.0)
    return True


def configure_qbittorrent(
    secrets: RuntimeSecrets,
    *,
    console: Console,
    config_dir: Path = CONFIG_DIR,
    compose_file: Path = COMPOSE_FILE,
    base_url: str = "http://127.0.0.1:8081",
    client: httpx.Client | None = None,
    skip_wait: bool = False,
    temp_password_override: str | None = None,
    via_vpn: bool = False,
    vpn_port_forwarding: bool = False,
    static_listen_port: int | None = None,
) -> tuple[str, str]:
    """Configure qBittorrent per TRaSH Guides and apply unified admin credentials.

    Returns `(username, password)` to register with Radarr/Sonarr/Lidarr.
    """
    if not skip_wait:
        wait_for_http(f"{base_url}/", timeout=120.0)

    target_user = secrets.admin_username or "admin"
    target_pass = secrets.admin_password

    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        logged_in = False
        active_pass = target_pass

        # 1. Try target credentials first (succeeds immediately on re-runs with same password)
        if target_pass and _try_login(http, base_url, target_user, target_pass):
            logged_in = True

        # 2. Try first-boot temporary password from container logs
        if not logged_in:
            temp_pass = (
                temp_password_override
                if temp_password_override is not None
                else _extract_temp_password_from_logs()
            )
            if temp_pass and _try_login(http, base_url, "admin", temp_pass):
                logged_in = True
                if not active_pass:
                    active_pass = temp_pass

        # 3. Fallback for legacy default credentials
        if not logged_in and _try_login(http, base_url, "admin", "adminadmin"):
            logged_in = True
            if not active_pass:
                active_pass = "adminadmin"

        # 4. Password was changed on a re-run: update qBittorrent.conf PBKDF2 hash offline and restart
        if not logged_in and target_pass and not skip_wait:
            if _reset_credentials_via_conf(
                target_user,
                target_pass,
                config_dir=config_dir,
                compose_file=compose_file,
                base_url=base_url,
                console=console,
            ):
                logged_in = _try_login(http, base_url, target_user, target_pass)

        if not logged_in:
            raise RuntimeError(
                "Could not authenticate with qBittorrent WebUI. "
                "Re-run with 'Update Web UI username & password' enabled to reset it automatically."
            )

        # Apply TRaSH Guides recommended preferences + unified WebUI credentials
        prefs: dict[str, object] = {
            "save_path": "/data/torrents/complete",
            "temp_path_enabled": True,
            "temp_path": "/data/torrents/incomplete",
            "auto_tmm_enabled": True,
            "torrent_changed_tmm_enabled": True,
            "save_path_changed_tmm_enabled": True,
            "category_changed_tmm_enabled": True,
            "torrent_content_layout": "Original",
            "incomplete_files_ext": True,
            "preallocate_all": False,
        }
        if via_vpn:
            prefs["upnp"] = False
            if vpn_port_forwarding:
                # Allow Gluetun (sharing 127.0.0.1 in the same network namespace) to update listen_port
                prefs["bypass_local_auth"] = True
                prefs["random_port"] = False
                pf_port = read_gluetun_forwarded_port(config_dir)
                if pf_port:
                    prefs["listen_port"] = pf_port
            elif static_listen_port:
                prefs["random_port"] = False
                prefs["listen_port"] = static_listen_port
        if target_user:
            prefs["web_ui_username"] = target_user
        if target_pass:
            prefs["web_ui_password"] = target_pass

        pref_resp = http.post(
            f"{base_url}/api/v2/app/setPreferences",
            data={"json": json.dumps(prefs)},
            headers=_qbt_headers(base_url),
        )
        pref_resp.raise_for_status()

        # Upsert TRaSH categories for movies, tv, and music
        cats_resp = http.get(
            f"{base_url}/api/v2/torrents/categories",
            headers=_qbt_headers(base_url),
        )
        cats_resp.raise_for_status()
        existing_cats = cats_resp.json() if cats_resp.content else {}

        desired_cats = {
            "movies": "/data/torrents/complete/movies",
            "tv": "/data/torrents/complete/tv",
            "music": "/data/torrents/complete/music",
        }
        for cat_name, cat_path in desired_cats.items():
            endpoint = (
                "/api/v2/torrents/editCategory"
                if cat_name in existing_cats
                else "/api/v2/torrents/createCategory"
            )
            cat_resp = http.post(
                f"{base_url}{endpoint}",
                data={"category": cat_name, "savePath": cat_path},
                headers=_qbt_headers(base_url),
            )
            cat_resp.raise_for_status()

        console.print(
            "[green]✓[/green] qBittorrent configured "
            "(port=[cyan]8081[/cyan], save=[cyan]/data/torrents/complete[/cyan], "
            "Auto TMM=on, categories: movies/tv/music"
            + (f", user={target_user}" if target_pass else "")
            + ")."
        )
        return target_user, active_pass
    finally:
        if own_client:
            http.close()
