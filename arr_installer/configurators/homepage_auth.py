"""Login for the Homepage dashboard: a Caddy reverse proxy with basic auth in front of it.

Homepage has no authentication of its own, so the compose stack puts Caddy on port 3000
and only Caddy can reach Homepage. The dashboard login is kept apart from the stack's
admin login: anyone who sees the dashboard also sees the API keys wired into its widgets,
but should not get the password that unlocks every *arr app.
"""

from __future__ import annotations

import re
import secrets as pysecrets
from pathlib import Path

import bcrypt
from rich.console import Console

from arr_installer.constants import (
    DEFAULT_HOMEPAGE_USERNAME,
    HOMEPAGE_CADDYFILE,
    HOMEPAGE_PASSWORD_FILE,
)
from arr_installer.models import RuntimeSecrets, StackState

MIN_PASSWORD_LENGTH = 8
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._@-]+$")


def default_homepage_username(admin_username: str) -> str:
    """Suggested dashboard user: 'dashboard', or 'homepage' if the admin already uses that."""
    if admin_username.strip().lower() == DEFAULT_HOMEPAGE_USERNAME:
        return "homepage"
    return DEFAULT_HOMEPAGE_USERNAME


def validate_homepage_username(username: str, admin_username: str) -> str | None:
    """Return an error message, or None when *username* can be the dashboard user."""
    if not username:
        return "Username cannot be empty"
    if not _USERNAME_RE.match(username):
        return "Use only letters, digits and . _ @ -"
    if username.lower() == admin_username.strip().lower():
        return "Use a different username than the *arr stack admin"
    return None


def validate_homepage_password(password: str, admin_password: str) -> str | None:
    """Return an error message, or None when *password* can be the dashboard password."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Use at least {MIN_PASSWORD_LENGTH} characters"
    if admin_password and password == admin_password:
        return "Use a different password than the *arr stack admin"
    return None


def hash_password(password: str) -> str:
    """bcrypt hash in the form Caddy's basic_auth accepts."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def render_caddyfile(username: str, password_hash: str) -> str:
    """Caddyfile that asks for the dashboard login, then proxies to Homepage."""
    return (
        "# Managed by arr-installer: re-run the installer to change the dashboard login.\n"
        "{\n"
        "\tadmin off\n"
        "}\n"
        "\n"
        ":3000 {\n"
        "\tbasic_auth {\n"
        f"\t\t{username} {password_hash}\n"
        "\t}\n"
        "\treverse_proxy homepage:3000\n"
        "}\n"
    )


def caddyfile_username(path: Path) -> str | None:
    """User the existing Caddyfile at *path* lets in, or None if there is none."""
    if not path.exists():
        return None
    in_block = False
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("basic_auth"):
            in_block = True
            continue
        if in_block:
            if stripped == "}":
                return None
            parts = stripped.split()
            if len(parts) == 2:
                return parts[0]
    return None


def _write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except PermissionError:
        pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except PermissionError:
        pass
    tmp.replace(path)


def write_homepage_auth(
    state: StackState,
    secrets: RuntimeSecrets,
    console: Console,
    *,
    caddyfile: Path = HOMEPAGE_CADDYFILE,
    password_file: Path = HOMEPAGE_PASSWORD_FILE,
    dry_run: bool = False,
) -> None:
    """Write the Caddyfile that guards Homepage, before the stack starts.

    A password given on this run replaces the saved login. Without one, the saved login is
    kept if it is for the same user; otherwise a random password is generated and saved
    root-only to *password_file*.
    """
    username = state.homepage_username
    error = validate_homepage_username(username, state.admin_username)
    if error:
        raise RuntimeError(f"Homepage dashboard username '{username}': {error}.")

    password = secrets.homepage_password
    generated = False
    if password:
        error = validate_homepage_password(password, secrets.admin_password)
        if error:
            raise RuntimeError(f"Homepage dashboard password: {error}.")
    elif caddyfile_username(caddyfile) == username:
        console.print(
            f"[green]✓[/green] Homepage dashboard login for [bold]{username}[/bold] kept."
        )
        return
    else:
        password = pysecrets.token_urlsafe(18)
        generated = True

    if dry_run:
        console.print(f"[dim](dry-run) Would write the Homepage login to {caddyfile}.[/dim]")
        return

    _write_private(caddyfile, render_caddyfile(username, hash_password(password)))
    if generated:
        _write_private(password_file, password + "\n")
        console.print(
            f"[bold yellow]![/bold yellow] No Homepage dashboard password was given: generated "
            f"one for [bold]{username}[/bold], saved root-only in [cyan]{password_file}[/cyan]."
        )
    else:
        password_file.unlink(missing_ok=True)
        console.print(f"[green]✓[/green] Homepage dashboard login set for [bold]{username}[/bold].")
