"""Docker Compose and Recyclarr YAML rendering and lifecycle management."""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, PackageLoader
from rich.console import Console

from arr_installer.constants import (
    COMPOSE_FILE,
    CONFIG_DIR,
    DOCKER_NETWORK,
    ENV_FILE,
    GLUETUN_ENV_FILE,
    STACK_DIR,
)
from arr_installer.docker.registry import APP_REGISTRY
from arr_installer.models import StackState
from arr_installer.system.ubuntu import run_cmd

_JINJA_ENV = Environment(
    loader=PackageLoader("arr_installer.docker", "templates"),
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


def flaresolverr_routes_via_vpn(state: StackState) -> bool:
    """FlareSolverr follows Prowlarr through Gluetun.

    Cloudflare ``cf_clearance`` cookies are bound to the solving IP, so FlareSolverr must
    exit from the same public IP as Prowlarr (and must not leak the host IP).
    """
    return (
        "flaresolverr" in state.apps
        and "prowlarr" in state.apps
        and state.vpn.routes_app("prowlarr")
    )


def flaresolverr_internal_url(state: StackState) -> str:
    """URL Prowlarr uses to reach FlareSolverr (shared netns when both are on Gluetun)."""
    return (
        "http://localhost:8191"
        if flaresolverr_routes_via_vpn(state)
        else "http://flaresolverr:8191"
    )


def render_compose_yaml(
    state: StackState,
    *,
    gluetun_env_file: Path = GLUETUN_ENV_FILE,
) -> str:
    """Render docker-compose.yml for the chosen apps, storage layout, and optional Gluetun VPN."""
    template = _JINJA_ENV.get_template("docker-compose.yml.j2")
    dri_groups: list[int] = []
    if state.render_gid is not None:
        dri_groups.append(state.render_gid)
    if state.video_gid is not None and state.video_gid not in dri_groups:
        dri_groups.append(state.video_gid)

    sabnzbd_local_incomplete = (
        state.storage.mode == "nas" and state.storage.sabnzbd_incomplete_mode == "local_ssd"
    )
    vpn = state.vpn
    return template.render(
        apps=state.apps,
        registry=APP_REGISTRY,
        network=DOCKER_NETWORK,
        sabnzbd_local_incomplete=sabnzbd_local_incomplete,
        jellyfin_hw_transcoding=state.jellyfin_hw_transcoding,
        jellyfin_media_readonly=state.jellyfin_media_readonly,
        dri_groups=dri_groups,
        docker_gid=state.docker_gid,
        vpn=vpn,
        gluetun_env_file=str(gluetun_env_file),
        qbit_via_vpn=vpn.routes_app("qbittorrent") and "qbittorrent" in state.apps,
        prowlarr_via_vpn=vpn.routes_app("prowlarr") and "prowlarr" in state.apps,
        flaresolverr_via_vpn=flaresolverr_routes_via_vpn(state),
    )


def render_env_file(state: StackState, *, config_dir: Path = CONFIG_DIR) -> str:
    """Render `.env` file consumed by docker-compose.yml."""
    lines = [
        f"PUID={state.puid}",
        f"PGID={state.pgid}",
        f"TZ={state.timezone}",
        f"CONFIG_DIR={config_dir}",
        f"MEDIA_ROOT={state.storage.media_root}",
        f"SABNZBD_INCOMPLETE_DIR={state.storage.sabnzbd_local_incomplete_path}",
    ]
    return "\n".join(lines) + "\n"


def render_recyclarr_yaml(state: StackState) -> str:
    """Render Recyclarr TRaSH Guides sync config for enabled Radarr/Sonarr apps."""
    template = _JINJA_ENV.get_template("recyclarr.yml.j2")
    return template.render(
        has_radarr="radarr" in state.apps,
        has_sonarr="sonarr" in state.apps,
        preset=state.recyclarr_preset,
    )


def render_stack_justfile() -> str:
    """Render the stack's justfile with simple docker compose recipes (up/down/restart...)."""
    return _JINJA_ENV.get_template("justfile.j2").render()


def write_compose_files(
    state: StackState,
    console: Console,
    *,
    compose_path: Path = COMPOSE_FILE,
    env_path: Path = ENV_FILE,
    justfile_path: Path | None = None,
    dry_run: bool = False,
) -> None:
    """Write docker-compose.yml, .env and a compose-helper justfile to STACK_DIR."""
    compose_content = render_compose_yaml(state)
    env_content = render_env_file(state)
    justfile_path = justfile_path or compose_path.parent / "justfile"

    if dry_run:
        console.print(
            f"[dim](dry-run) Would write {compose_path}, {env_path} and {justfile_path}.[/dim]"
        )
        return

    compose_path.parent.mkdir(parents=True, exist_ok=True)
    compose_path.write_text(compose_content, encoding="utf-8")
    env_path.write_text(env_content, encoding="utf-8")
    justfile_path.write_text(render_stack_justfile(), encoding="utf-8")
    console.print(
        f"[green]✓[/green] Generated [cyan]{compose_path}[/cyan], [cyan]{env_path}[/cyan] "
        f"and [cyan]{justfile_path}[/cyan]."
    )


def compose_down(
    console: Console,
    *,
    stack_dir: Path = STACK_DIR,
    dry_run: bool = False,
) -> None:
    """Stop running stack containers cleanly before storage/mount changes."""
    compose_file = stack_dir / "docker-compose.yml"
    if not compose_file.exists():
        return
    console.print("Stopping existing *arr containers cleanly...")
    if dry_run:
        console.print("[dim](dry-run) Would run: docker compose down[/dim]")
        return
    run_cmd(
        ["docker", "compose", "-f", str(compose_file), "down"],
        check=False,
    )


def compose_up(
    console: Console,
    *,
    stack_dir: Path = STACK_DIR,
    pull: bool = True,
    dry_run: bool = False,
) -> None:
    """Pull images and start/recreate containers with `--remove-orphans`."""
    compose_file = stack_dir / "docker-compose.yml"
    if dry_run:
        console.print("[dim](dry-run) Would pull images and run docker compose up -d.[/dim]")
        return
    if pull:
        console.print("Pulling container images (this may take a moment on first run)...")
        run_cmd(["docker", "compose", "-f", str(compose_file), "pull", "--quiet"])
    console.print("Starting containers...")
    run_cmd(
        [
            "docker",
            "compose",
            "-f",
            str(compose_file),
            "up",
            "-d",
            "--remove-orphans",
        ]
    )
    console.print("[green]✓[/green] Containers are up.")
