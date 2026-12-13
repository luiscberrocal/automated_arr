"""CLI entrypoint and end-to-end orchestration for arr-installer."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from rich.console import Console

from arr_installer.configurators.base import wait_for_http
from arr_installer.configurators.bazarr import configure_bazarr
from arr_installer.configurators.homepage import configure_homepage
from arr_installer.configurators.homepage_auth import (
    default_homepage_username,
    write_homepage_auth,
)
from arr_installer.configurators.jellyfin import configure_jellyfin
from arr_installer.configurators.lidarr import configure_lidarr
from arr_installer.configurators.prowlarr import configure_prowlarr
from arr_installer.configurators.qbittorrent import configure_qbittorrent, stop_all_torrents
from arr_installer.configurators.radarr import configure_radarr
from arr_installer.configurators.recyclarr import configure_recyclarr
from arr_installer.configurators.sabnzbd import configure_sabnzbd
from arr_installer.configurators.sonarr import configure_sonarr
from arr_installer.constants import (
    CONFIG_DIR,
    GLUETUN_ENV_FILE,
    HOMEPAGE_AUTH_DIR,
    LEGACY_GLUETUN_ENV_FILE,
    STACK_DIR,
    VPN_ROUTABLE_APPS,
)
from arr_installer.docker.compose import (
    compose_down,
    compose_up,
    flaresolverr_internal_url,
    flaresolverr_routes_via_vpn,
    write_compose_files,
)
from arr_installer.docker.vpn import (
    build_gluetun_secret_env,
    install_custom_openvpn_config,
    migrate_legacy_gluetun_env_file,
    write_gluetun_env_file,
)
from arr_installer.models import IndexerSpec, MigrationAction, RuntimeSecrets, StackState
from arr_installer.parsing import is_ascii_digits
from arr_installer.paths import (
    STACK_DIR_ENV_VAR,
    read_stack_dir_pointer,
    validate_stack_dir,
    write_stack_dir_pointer,
)
from arr_installer.public_access import app_url, write_nginx_example
from arr_installer.state import diff_states, load_state, save_state
from arr_installer.system.nas import apply_nas_mount
from arr_installer.system.snap_docker import ensure_snap_docker_can_see
from arr_installer.system.storage import ensure_trash_directories, migrate_storage_data
from arr_installer.system.ubuntu import (
    detect_system_info,
    ensure_docker_installed,
    ensure_system_packages,
    get_docker_gid,
    lan_subnet_for_ip,
)
from arr_installer.ui.wizard import WizardResult, run_wizard
from arr_installer.verify import run_verification


def _load_non_interactive(
    config_path: Path,
    existing: StackState | None,
    sys_info,
) -> WizardResult:
    """Load desired configuration from a JSON file for unattended/CI runs."""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    state = StackState.from_dict(raw)
    # Fill detected host defaults if omitted
    if "puid" not in raw:
        state.puid = sys_info.default_uid
    if "pgid" not in raw:
        state.pgid = sys_info.default_gid
    if "username" not in raw:
        state.username = sys_info.default_user
    if "render_gid" not in raw:
        state.render_gid = sys_info.render_gid
    if "video_gid" not in raw:
        state.video_gid = sys_info.video_gid
    if state.vpn.enabled and (
        "vpn" not in raw
        or "outbound_subnets" not in raw.get("vpn", {})
        or state.vpn.outbound_subnets == "192.168.0.0/16,10.0.0.0/8,172.16.0.0/12"
    ):
        state.vpn.outbound_subnets = lan_subnet_for_ip(sys_info.primary_ip)
    if state.vpn.enabled and "routed_apps" not in raw.get("vpn", {}):
        # Same default as the wizard: Prowlarr too, so trackers never see the home IP.
        state.vpn.routed_apps = [a for a in VPN_ROUTABLE_APPS if a in state.apps]

    secrets_raw = raw.get("secrets", {})
    admin_user = secrets_raw.get("admin_username") or state.admin_username or "admin"
    state.admin_username = admin_user
    if secrets_raw.get("homepage_username"):
        state.homepage_username = secrets_raw["homepage_username"]
    elif "homepage_username" not in raw:
        state.homepage_username = (
            existing.homepage_username if existing else default_homepage_username(admin_user)
        )
    indexers = [
        IndexerSpec(
            schema_name=item["schema_name"],
            display_name=item.get("display_name") or item["schema_name"],
            protocol=item.get("protocol", "usenet"),
            api_key=item.get("api_key", ""),
            base_url=item.get("base_url", ""),
        )
        for item in secrets_raw.get("indexers", [])
    ]
    secrets = RuntimeSecrets(
        admin_username=admin_user,
        admin_password=secrets_raw.get("admin_password", ""),
        homepage_username=state.homepage_username,
        homepage_password=secrets_raw.get("homepage_password", ""),
        smb_password=secrets_raw.get("smb_password", ""),
        jellyfin_username=secrets_raw.get("jellyfin_username", ""),
        jellyfin_password=secrets_raw.get("jellyfin_password", ""),
        usenet_host=secrets_raw.get("usenet_host", ""),
        usenet_port=int(secrets_raw.get("usenet_port", 563)),
        usenet_ssl=bool(secrets_raw.get("usenet_ssl", True)),
        usenet_username=secrets_raw.get("usenet_username", ""),
        usenet_password=secrets_raw.get("usenet_password", ""),
        usenet_connections=int(secrets_raw.get("usenet_connections", 20)),
        indexers=indexers,
        vpn_wireguard_private_key=secrets_raw.get("vpn_wireguard_private_key", ""),
        vpn_wireguard_addresses=secrets_raw.get("vpn_wireguard_addresses", ""),
        vpn_wireguard_public_key=secrets_raw.get("vpn_wireguard_public_key", ""),
        vpn_wireguard_endpoint_ip=secrets_raw.get("vpn_wireguard_endpoint_ip", ""),
        vpn_wireguard_endpoint_port=str(secrets_raw.get("vpn_wireguard_endpoint_port", "")),
        vpn_wireguard_preshared_key=secrets_raw.get("vpn_wireguard_preshared_key", ""),
        vpn_openvpn_user=secrets_raw.get("vpn_openvpn_user", ""),
        vpn_openvpn_password=secrets_raw.get("vpn_openvpn_password", ""),
        vpn_custom_openvpn_src=secrets_raw.get("vpn_custom_openvpn_src", ""),
        qbittorrent_current_password=secrets_raw.get("qbittorrent_current_password", ""),
    )
    migration_action: MigrationAction = raw.get("migration_action", "copy_keep")
    purge_removed = bool(raw.get("purge_removed_configs", False))
    diff = diff_states(existing, state)
    return WizardResult(
        state=state,
        secrets=secrets,
        diff=diff,
        migration_action=migration_action,
        purge_removed_configs=purge_removed,
        # Unattended runs stop torrents unless the config file says otherwise.
        stop_torrents_before_vpn_off=bool(raw.get("stop_torrents_before_vpn_off", True)),
    )


def _host_paths(state: StackState) -> dict[str, str | Path]:
    """Host folders the containers bind-mount or read, labelled for error messages."""
    paths: dict[str, str | Path] = {
        "Stack directory": STACK_DIR,
        "Media folder": state.storage.media_root,
    }
    if state.storage.mode == "nas" and state.storage.sabnzbd_incomplete_mode == "local_ssd":
        paths["SABnzbd incomplete folder"] = state.storage.sabnzbd_local_incomplete_path
    return paths


def _stop_torrents_leaving_vpn(
    result: WizardResult,
    existing: StackState | None,
    console: Console,
    *,
    dry_run: bool,
) -> None:
    """Stop every torrent while qBittorrent is still behind the VPN, before it leaves it.

    Runs before anything in the stack changes, so a failure leaves the VPN setup intact.
    """
    if existing is None or "qbittorrent" not in result.diff.apps_leaving_vpn:
        return
    if not result.stop_torrents_before_vpn_off:
        console.print(
            "[bold yellow]![/bold yellow] qBittorrent is leaving the VPN with its torrents "
            "running: they resume from your home IP."
        )
        return
    if dry_run:
        console.print("[dim]Would stop all qBittorrent torrents before leaving the VPN.[/dim]")
        return
    secrets = result.secrets
    try:
        stop_all_torrents(
            existing.admin_username,
            [secrets.qbittorrent_current_password, secrets.admin_password],
        )
    except RuntimeError as exc:
        raise RuntimeError(
            f"{exc}\nNothing was changed and qBittorrent is still behind the VPN. "
            "Stop the torrents in qBittorrent's Web UI and re-run, or re-run and choose "
            "to keep them running."
        ) from exc
    console.print(
        "[green]✓[/green] Stopped all torrents before leaving the VPN; "
        "resume them in qBittorrent when you're ready."
    )


def execute_deployment(
    result: WizardResult,
    existing: StackState | None,
    sys_info,
    console: Console,
    *,
    dry_run: bool = False,
) -> int:
    """Run all provisioning, storage/migration, compose, and TRaSH API steps."""
    state = result.state
    diff = result.diff

    console.rule("[bold cyan]Phase 1: System Prerequisites & Docker[/bold cyan]")
    # Before any change: snap Docker silently sees empty folders outside /home, /media, /mnt.
    ensure_snap_docker_can_see(_host_paths(state))
    ensure_system_packages(console, dry_run=dry_run)
    ensure_docker_installed(
        console,
        codename=sys_info.codename,
        username=state.username,
        dry_run=dry_run,
    )
    if state.docker_gid is None:
        state.docker_gid = get_docker_gid()

    console.rule("[bold cyan]Phase 2: Storage, NAS Mounts & TRaSH Directories[/bold cyan]")
    _stop_torrents_leaving_vpn(result, existing, console, dry_run=dry_run)
    if diff.needs_stack_stop_before_storage or (not diff.is_first_install and diff.vpn_changed):
        compose_down(console, dry_run=dry_run)

    old_mount_point = existing.storage.mount_point if existing else None
    if diff.nas_mount_changed or state.storage.mode == "nas":
        apply_nas_mount(
            state.storage.nas if state.storage.mode == "nas" else None,
            old_mount_point=old_mount_point,
            puid=state.puid,
            pgid=state.pgid,
            smb_password=result.secrets.smb_password,
            console=console,
            dry_run=dry_run,
        )

    ensure_trash_directories(state, console, dry_run=dry_run)

    if diff.storage_changed and diff.old_media_root:
        migrate_storage_data(
            diff.old_media_root,
            diff.new_media_root,
            result.migration_action,
            console,
            dry_run=dry_run,
        )

    console.rule("[bold cyan]Phase 3: Docker Compose Stack[/bold cyan]")
    if state.vpn.enabled:
        if result.secrets.vpn_custom_openvpn_src:
            install_custom_openvpn_config(
                Path(result.secrets.vpn_custom_openvpn_src),
                dry_run=dry_run,
            )
        vpn_env = build_gluetun_secret_env(state.vpn, result.secrets)
        if vpn_env:
            write_gluetun_env_file(vpn_env, dry_run=dry_run)
            console.print(
                f"[green]✓[/green] Saved root-only Gluetun VPN credentials to [cyan]{GLUETUN_ENV_FILE}[/cyan]."
            )
        elif not GLUETUN_ENV_FILE.exists() and not dry_run:
            if state.vpn.provider == "custom" and state.vpn.vpn_type == "openvpn":
                write_gluetun_env_file({}, dry_run=dry_run)
            else:
                raise RuntimeError(
                    f"Gluetun VPN credentials file {GLUETUN_ENV_FILE} does not exist. "
                    "Re-run and enter your VPN credentials."
                )
    elif not dry_run:
        GLUETUN_ENV_FILE.unlink(missing_ok=True)
        LEGACY_GLUETUN_ENV_FILE.unlink(missing_ok=True)

    if "homepage" in state.apps:
        # The proxy mounts this file: it must exist before the stack starts.
        write_homepage_auth(state, result.secrets, console, dry_run=dry_run)

    write_nginx_example(state, console, upstream_host=sys_info.primary_ip, dry_run=dry_run)

    write_compose_files(state, console, dry_run=dry_run)
    compose_up(console, pull=True, dry_run=dry_run)

    # Optionally purge removed app configs only after compose --remove-orphans stops them
    if result.purge_removed_configs and diff.removed_apps and not dry_run:
        for app_id in diff.removed_apps:
            cfg = CONFIG_DIR / app_id
            if cfg.exists():
                shutil.rmtree(cfg)
                console.print(f"[dim]Removed config directory {cfg}[/dim]")
            if app_id == "homepage" and HOMEPAGE_AUTH_DIR.exists():
                shutil.rmtree(HOMEPAGE_AUTH_DIR)
                console.print(f"[dim]Removed config directory {HOMEPAGE_AUTH_DIR}[/dim]")

    if dry_run:
        console.print("\n[bold green]Dry-run completed without making system changes.[/bold green]")
        return 0

    console.rule("[bold cyan]Phase 4: TRaSH Guides Auto-Configuration[/bold cyan]")
    sab_key: str | None = None
    qbit_creds: tuple[str, str] | None = None
    admin_creds: tuple[str, str] | None = (
        (result.secrets.admin_username, result.secrets.admin_password)
        if result.secrets.admin_password
        else None
    )
    arr_keys: dict[str, str] = {}

    if "sabnzbd" in state.apps:
        sab_key = configure_sabnzbd(
            state,
            result.secrets,
            hostname=sys_info.hostname,
            primary_ip=sys_info.primary_ip,
            console=console,
        )

    qbit_via_vpn = state.vpn.routes_app("qbittorrent")
    qbit_host = "gluetun" if qbit_via_vpn else "qbittorrent"
    prowlarr_internal_url = (
        "http://gluetun:9696" if state.vpn.routes_app("prowlarr") else "http://prowlarr:9696"
    )
    static_qbit_port: int | None = None
    if state.vpn.firewall_vpn_input_ports:
        first_port = state.vpn.firewall_vpn_input_ports.split(",")[0].strip()
        if is_ascii_digits(first_port):
            static_qbit_port = int(first_port)

    if "qbittorrent" in state.apps:
        if (
            existing is not None
            and "qbittorrent" in existing.apps
            and not result.secrets.admin_password
        ):
            console.print(
                "[green]✓[/green] qBittorrent already configured "
                "(preserving existing settings & credentials)."
            )
        else:
            qbit_creds = configure_qbittorrent(
                result.secrets,
                console=console,
                via_vpn=qbit_via_vpn,
                vpn_port_forwarding=state.vpn.port_forwarding,
                static_listen_port=static_qbit_port,
            )

    if "radarr" in state.apps:
        arr_keys["radarr"] = configure_radarr(
            sabnzbd_api_key=sab_key,
            qbittorrent_creds=qbit_creds,
            qbittorrent_host=qbit_host,
            admin_creds=admin_creds,
            console=console,
        )

    if "sonarr" in state.apps:
        arr_keys["sonarr"] = configure_sonarr(
            sabnzbd_api_key=sab_key,
            qbittorrent_creds=qbit_creds,
            qbittorrent_host=qbit_host,
            admin_creds=admin_creds,
            console=console,
        )

    if "lidarr" in state.apps:
        arr_keys["lidarr"] = configure_lidarr(
            sabnzbd_api_key=sab_key,
            qbittorrent_creds=qbit_creds,
            qbittorrent_host=qbit_host,
            admin_creds=admin_creds,
            console=console,
        )

    flaresolverr_url: str | None = None
    if "flaresolverr" in state.apps:
        flaresolverr_url = flaresolverr_internal_url(state)
        wait_for_http("http://127.0.0.1:8191/health", timeout=60.0)
        via = " (via Gluetun VPN)" if flaresolverr_routes_via_vpn(state) else ""
        console.print(
            f"[green]✓[/green] FlareSolverr ready on [cyan]{flaresolverr_url}[/cyan]{via}."
        )

    if "prowlarr" in state.apps:
        arr_keys["prowlarr"] = configure_prowlarr(
            arr_api_keys=arr_keys,
            removed_apps=diff.removed_apps,
            admin_creds=admin_creds,
            indexers=result.secrets.indexers,
            prowlarr_internal_url=prowlarr_internal_url,
            flaresolverr_url=flaresolverr_url,
            console=console,
        )

    bazarr_key: str | None = None
    if "bazarr" in state.apps:
        bazarr_key = configure_bazarr(
            radarr_api_key=arr_keys.get("radarr"),
            sonarr_api_key=arr_keys.get("sonarr"),
            admin_creds=admin_creds,
            console=console,
        )

    if "recyclarr" in state.apps and ("radarr" in state.apps or "sonarr" in state.apps):
        configure_recyclarr(
            state,
            radarr_api_key=arr_keys.get("radarr"),
            sonarr_api_key=arr_keys.get("sonarr"),
            console=console,
        )

    if "jellyfin" in state.apps:
        configure_jellyfin(
            state,
            result.secrets,
            console=console,
        )

    if "seerr" in state.apps:
        wait_for_http("http://127.0.0.1:5055/api/v1/status", timeout=90.0)
        console.print(
            "[green]✓[/green] Seerr ready (sign in with Jellyfin at "
            f"[cyan]{app_url(state, 'seerr', sys_info.primary_ip)}[/cyan] using [bold]http://jellyfin:8096[/bold])."
        )

    if "homepage" in state.apps:
        configure_homepage(
            state,
            primary_ip=sys_info.primary_ip,
            arr_api_keys=arr_keys,
            sabnzbd_api_key=sab_key,
            qbittorrent_creds=qbit_creds,
            bazarr_api_key=bazarr_key,
            console=console,
        )

    save_state(state)
    write_stack_dir_pointer(STACK_DIR)

    console.rule("[bold cyan]Phase 5: Verification[/bold cyan]")
    report = run_verification(state, primary_ip=sys_info.primary_ip, console=console)
    return 0 if report.all_critical_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="arr-installer",
        description=(
            "Guided TRaSH-Guides *arr stack installer & configurator for Ubuntu Server "
            "and derivatives such as Pop!_OS"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview all changes without modifying the system or starting containers",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Run non-interactively using a JSON configuration file",
    )
    parser.add_argument(
        "--stack-dir",
        default=None,
        help=(
            "Install directory for the stack, absolute or relative to the current directory "
            f"(default: ${STACK_DIR_ENV_VAR}, else the directory of the last install, "
            "else /opt/arr-stack)"
        ),
    )
    args = parser.parse_args(argv)

    console = Console()
    if args.stack_dir is not None:
        try:
            requested = validate_stack_dir(args.stack_dir, base=Path.cwd())
        except ValueError as exc:
            parser.error(f"--stack-dir: {exc}")
        if requested != STACK_DIR:
            # Paths were bound when the package was imported; only the entry point can apply it.
            console.print(
                f"[bold red]Error:[/bold red] --stack-dir {requested} was given after the "
                f"installer loaded with {STACK_DIR}. Run it through the `arr-installer` command."
            )
            return 2

    previous = read_stack_dir_pointer()
    if previous is not None and previous != STACK_DIR and (previous / "state.json").exists():
        console.print(
            f"[yellow]Warning:[/yellow] an existing stack is installed in [cyan]{previous}[/cyan], "
            f"but this run uses [cyan]{STACK_DIR}[/cyan]. Its settings will not be reused, and "
            "its containers share names with the new stack. Stop it first with "
            f"[bold]docker compose down[/bold] in {previous}, or pass --stack-dir {previous}."
        )
    console.print(f"Stack directory: [cyan]{STACK_DIR}[/cyan]")

    try:
        sys_info = detect_system_info()
        # Fail before the wizard, not after it and a long image pull.
        ensure_snap_docker_can_see(
            {"Stack directory": STACK_DIR},
            hint="Re-run with --stack-dir <folder>.",
        )
        if migrate_legacy_gluetun_env_file(dry_run=args.dry_run):
            console.print(
                f"Moved saved Gluetun VPN credentials from {LEGACY_GLUETUN_ENV_FILE} "
                f"to [cyan]{GLUETUN_ENV_FILE}[/cyan]."
            )
        existing = load_state()

        if args.config:
            result = _load_non_interactive(args.config, existing, sys_info)
        else:
            # Ensure NFS/SMB tools exist before interactive NAS discovery runs
            ensure_system_packages(console, dry_run=args.dry_run)
            result = run_wizard(sys_info, existing, console)

        return execute_deployment(
            result,
            existing,
            sys_info,
            console,
            dry_run=args.dry_run,
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled by user.[/yellow]")
        return 130
    except Exception as exc:
        console.print(f"\n[bold red]Error:[/bold red] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
