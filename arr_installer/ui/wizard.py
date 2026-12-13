"""Interactive guided TUI wizard with checkboxes, NAS discovery, and migration prompts."""

from __future__ import annotations

from pathlib import Path

import questionary
import questionary.prompts.common as _q_common
from questionary import Choice, Separator, Style
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from arr_installer.configurators.homepage_auth import (
    caddyfile_username,
    default_homepage_username,
    validate_homepage_password,
    validate_homepage_username,
)
from arr_installer.constants import (
    DEFAULT_LOCAL_INCOMPLETE_DIR,
    DEFAULT_LOCAL_MEDIA_DIR,
    DEFAULT_NAS_MOUNT_POINT,
    GLUETUN_ENV_FILE,
    HOMEPAGE_CADDYFILE,
    NGINX_EXAMPLE_FILE,
    RECYCLARR_PRESETS,
    VPN_ROUTABLE_APPS,
)
from arr_installer.docker.registry import APP_ORDER, APP_REGISTRY
from arr_installer.docker.vpn import (
    VPN_PROVIDER_ORDER,
    VPN_PROVIDERS,
    fetch_nordvpn_wireguard_key,
    parse_wireguard_conf,
)
from arr_installer.models import (
    IndexerSpec,
    MigrationAction,
    NasConfig,
    NasShare,
    PublicAccessConfig,
    RuntimeSecrets,
    StackState,
    StorageConfig,
    VpnConfig,
)
from arr_installer.parsing import has_parent_segment, is_ascii_digits
from arr_installer.public_access import PUBLIC_WEB_APPS, normalize_domain, validate_domain
from arr_installer.schemas import WizardResult
from arr_installer.state import diff_states
from arr_installer.system.nas import (
    check_nas_reachable,
    discover_nfs_shares,
    discover_smb_shares,
)
from arr_installer.system.snap_docker import default_host_dir, validate_host_dir
from arr_installer.system.storage import directory_has_files
from arr_installer.system.ubuntu import SystemInfo, lan_subnet_for_ip

# Render unmistakable [✓] / [ ] ticks instead of ● / ○ dots
_q_common.INDICATOR_SELECTED = "[✓]"
_q_common.INDICATOR_UNSELECTED = "[ ]"

# Explicit `noreverse` prevents prompt_toolkit's default solid-block highlight on ticked items
_STYLE = Style(
    [
        ("qmark", "fg:#00d7af bold"),
        ("question", "bold"),
        ("answer", "fg:#5fd7ff bold"),
        ("pointer", "fg:#00d7ff bold"),
        ("highlighted", "fg:#00d7ff bold noreverse"),
        ("selected", "fg:#5fd787 noreverse"),
        ("text", "noreverse"),
        ("separator", "fg:#808080 bold"),
        ("instruction", "fg:#808080"),
    ]
)

_INDEXER_PRESETS: list[tuple[str, str, str, bool, str]] = [
    # (schema_name, display_name, protocol, needs_api_key, description)
    ("NZBgeek", "NZBgeek", "usenet", True, "Popular Usenet indexer (API key)"),
    ("NzbPlanet", "NzbPlanet", "usenet", True, "Usenet indexer (API key)"),
    ("DrunkenSlug", "DrunkenSlug", "usenet", True, "Usenet indexer (API key)"),
    ("NZBFinder", "NZBFinder", "usenet", True, "Usenet indexer (API key)"),
    ("DOGnzb", "DOGnzb", "usenet", True, "Usenet indexer (API key)"),
    ("altHUB", "altHUB", "usenet", True, "Usenet indexer (API key)"),
    (
        "Generic Newznab",
        "Custom Newznab",
        "usenet",
        True,
        "Any other Newznab Usenet indexer (URL + API key)",
    ),
    ("YTS", "YTS", "torrent", False, "Public movie torrent indexer (no API key needed)"),
    ("EZTV", "EZTV", "torrent", False, "Public TV torrent indexer (no API key needed)"),
    ("1337x", "1337x", "torrent", False, "Public general torrent indexer (no API key needed)"),
    ("Nyaa.si", "Nyaa.si", "torrent", False, "Public anime torrent indexer (no API key needed)"),
    (
        "Generic Torznab",
        "Custom Torznab",
        "torrent",
        True,
        "Any private/custom Torznab indexer (URL + API key)",
    ),
]


def _ask(question: questionary.Question):
    """Execute a questionary prompt and exit cleanly on Ctrl+C."""
    answer = question.ask()
    if answer is None:
        raise KeyboardInterrupt("Wizard cancelled by user.")
    return answer


def _prompt_vpn_mode(existing: StackState | None) -> bool:
    """Ask upfront whether to deploy standard stack or Gluetun VPN-protected stack."""
    default_mode = "vpn" if (existing and existing.vpn.enabled) else "standard"
    mode = _ask(
        questionary.select(
            "Choose your installation mode:",
            choices=[
                Choice(
                    "Standard *arr Stack (No VPN — for testing or Usenet-only; "
                    "torrents & indexers see your home IP)",
                    value="standard",
                ),
                Choice(
                    "VPN-Protected *arr Stack with Gluetun kill-switch (routes torrents through VPN)",
                    value="vpn",
                ),
            ],
            default=default_mode,
            style=_STYLE,
        )
    )
    return mode == "vpn"


def _prompt_apps(existing: StackState | None, *, vpn_enabled: bool = False) -> list[str]:
    selected_defaults = set(existing.apps) if existing else None
    choices: list[Choice] = []
    for app_id in APP_ORDER:
        app = APP_REGISTRY[app_id]
        port_tag = f"[:{app.port}]" if app.port else "[cron]"
        if selected_defaults is not None:
            checked = app_id in selected_defaults
        else:
            checked = app.default_selected or (vpn_enabled and app_id == "qbittorrent")
        choices.append(
            Choice(
                title=f"{app.name:<11} {port_tag:<8} {app.description}",
                value=app_id,
                checked=checked,
            )
        )

    while True:
        apps: list[str] = _ask(
            questionary.checkbox(
                "Select the programs to install:",
                choices=choices,
                instruction="(↑/↓ move, SPACE to tick [✓] / untick [ ], ENTER to confirm)",
                style=_STYLE,
            )
        )
        if apps:
            return apps
        print("Please select at least one program.")


def _prompt_vpn_config(
    existing: StackState | None,
    apps: list[str],
    secrets: RuntimeSecrets,
    sys_info: SystemInfo,
    console: Console,
) -> VpnConfig:
    """Collect Gluetun VPN provider, protocol, routing, and credentials."""
    prev = existing.vpn if existing else VpnConfig()

    console.print(
        Panel.fit(
            "[bold cyan]Gluetun VPN Kill-Switch Configuration[/bold cyan]\n"
            "Routed apps share Gluetun's network namespace — if the VPN tunnel drops, "
            "all torrent traffic is blocked automatically.\n"
            "• qBittorrent WebUI stays on [bold]:8081[/bold] (published via Gluetun); "
            "host torrent port [bold]6881[/bold] is closed so peers only connect via VPN.\n"
            "• Radarr/Sonarr/Lidarr are automatically pointed to [bold]gluetun:8081[/bold].",
            border_style="cyan",
        )
    )

    # Which apps to route through Gluetun
    routable = [a for a in VPN_ROUTABLE_APPS if a in apps]
    if len(routable) == 2:
        # Route both unless an earlier VPN install deliberately left Prowlarr out.
        kept_prowlarr_out = prev.enabled and "prowlarr" not in prev.routed_apps
        default_route = "qbittorrent" if kept_prowlarr_out else "both"
        route_choice = _ask(
            questionary.select(
                "Which apps should route their traffic through the Gluetun VPN tunnel?",
                choices=[
                    Choice(
                        "qBittorrent + Prowlarr (Recommended — tracker sites never see "
                        "your home IP)",
                        value="both",
                    ),
                    Choice(
                        "qBittorrent only (indexer searches & .torrent downloads use your home IP)",
                        value="qbittorrent",
                    ),
                ],
                default=default_route,
                style=_STYLE,
            )
        )
        routed_apps = ["qbittorrent", "prowlarr"] if route_choice == "both" else ["qbittorrent"]
    elif routable:
        routed_apps = list(routable)
    else:
        routed_apps = []

    # Provider selection
    prev_spec_id = prev.provider
    if prev.provider == "custom":
        prev_spec_id = "custom_wg" if prev.vpn_type == "wireguard" else "custom_ovpn"
    if prev_spec_id not in VPN_PROVIDERS:
        prev_spec_id = "protonvpn"

    spec_id: str = _ask(
        questionary.select(
            "Select your VPN provider:",
            choices=[
                Choice(title=VPN_PROVIDERS[pid].display_name, value=pid)
                for pid in VPN_PROVIDER_ORDER
            ],
            default=prev_spec_id,
            style=_STYLE,
        )
    )
    spec = VPN_PROVIDERS[spec_id]
    console.print(f"[dim]Tip: {spec.credential_hint}[/dim]")

    # Protocol selection
    if len(spec.protocols) > 1:
        default_proto = prev.vpn_type if prev.vpn_type in spec.protocols else spec.protocols[0]
        vpn_type = _ask(
            questionary.select(
                f"Select VPN protocol for {spec.gluetun_provider.title()}:",
                choices=[
                    Choice(
                        f"{p.upper()}" + (" (Recommended)" if idx == 0 else ""),
                        value=p,
                    )
                    for idx, p in enumerate(spec.protocols)
                ],
                default=default_proto,
                style=_STYLE,
            )
        )
    else:
        vpn_type = spec.protocols[0]

    # ProtonVPN Free vs Paid + Port Forwarding options
    free_only = False
    port_forwarding = False
    firewall_vpn_input_ports = prev.firewall_vpn_input_ports

    if spec.supports_free_only:
        tier = _ask(
            questionary.select(
                "Which ProtonVPN plan are you using?",
                choices=[
                    Choice(
                        "Paid plan (Proton VPN Plus / Unlimited — supports P2P & Port Forwarding)",
                        value="paid",
                    ),
                    Choice(
                        "Free tier (FREE_ONLY=on — no P2P/torrenting or port forwarding)",
                        value="free",
                    ),
                ],
                default="free" if prev.free_only else "paid",
                style=_STYLE,
            )
        )
        free_only = tier == "free"

    if (
        spec.supports_port_forwarding
        and vpn_type in spec.port_forwarding_protocols
        and not free_only
    ):
        port_forwarding = _ask(
            questionary.confirm(
                "Enable Gluetun native VPN Port Forwarding (auto-updates qBittorrent listen port)?",
                default=prev.port_forwarding if existing and prev.enabled else True,
                style=_STYLE,
            )
        )

    if spec.supports_static_input_port:
        firewall_vpn_input_ports = _ask(
            questionary.text(
                "Optional static forwarded port (e.g. AirVPN reserved port; leave empty if none):",
                default=prev.firewall_vpn_input_ports,
                validate=lambda v: (
                    True
                    if not v.strip() or all(is_ascii_digits(p.strip()) for p in v.split(","))
                    else "Enter numeric port(s) separated by commas, or leave empty"
                ),
                style=_STYLE,
            )
        ).strip()

    # Check if we can reuse existing root-only Gluetun credentials on re-run
    reuse_creds = False
    if (
        existing
        and existing.vpn.enabled
        and existing.vpn.provider == spec.gluetun_provider
        and existing.vpn.vpn_type == vpn_type
        and GLUETUN_ENV_FILE.exists()
    ):
        reuse_creds = _ask(
            questionary.confirm(
                f"Keep existing saved VPN credentials in {GLUETUN_ENV_FILE}?",
                default=True,
                style=_STYLE,
            )
        )

    custom_ovpn_path = prev.custom_openvpn_config_path
    if not reuse_creds:
        if vpn_type == "wireguard":
            _prompt_wireguard_credentials(spec, secrets, console)
        else:
            if spec.id == "custom_ovpn":
                src = _ask(
                    questionary.text(
                        "Path to your custom .ovpn / .conf file on this server:",
                        default=custom_ovpn_path,
                        validate=lambda v: (
                            True
                            if v.strip() and Path(v.strip()).expanduser().is_file()
                            else "File not found — enter a valid .ovpn file path"
                        ),
                        style=_STYLE,
                    )
                ).strip()
                resolved = str(Path(src).expanduser())
                secrets.vpn_custom_openvpn_src = resolved
                custom_ovpn_path = resolved
                secrets.vpn_openvpn_user = _ask(
                    questionary.text(
                        "OpenVPN username (leave empty if embedded in .ovpn):",
                        style=_STYLE,
                    )
                ).strip()
                if secrets.vpn_openvpn_user:
                    secrets.vpn_openvpn_password = _ask(
                        questionary.password("OpenVPN password:", style=_STYLE)
                    )
            else:
                secrets.vpn_openvpn_user = _ask(
                    questionary.text(
                        f"{spec.gluetun_provider.title()} OpenVPN service username:",
                        validate=lambda v: True if v.strip() else "Username cannot be empty",
                        style=_STYLE,
                    )
                ).strip()
                secrets.vpn_openvpn_password = _ask(
                    questionary.password(
                        f"{spec.gluetun_provider.title()} OpenVPN service password:",
                        validate=lambda v: True if v.strip() else "Password cannot be empty",
                        style=_STYLE,
                    )
                )

    # Server location filter (not needed for custom configs)
    server_countries = ""
    server_regions = ""
    if spec.gluetun_provider != "custom":
        if spec.uses_regions:
            server_regions = _ask(
                questionary.text(
                    "VPN Server Region (e.g. CA Toronto, Netherlands — leave empty for auto):",
                    default=prev.server_regions,
                    style=_STYLE,
                )
            ).strip()
        else:
            server_countries = _ask(
                questionary.text(
                    "VPN Server Country (e.g. Netherlands, Switzerland, United States — leave empty for auto):",
                    default=prev.server_countries,
                    style=_STYLE,
                )
            ).strip()

    default_subnet = lan_subnet_for_ip(sys_info.primary_ip)
    prev_subnet = prev.outbound_subnets
    # Only a subnet saved with VPN enabled is the user's choice; a fresh or VPN-off state
    # just carries the schema default, which may not even contain this host's LAN.
    if (
        not prev.enabled
        or not prev_subnet
        or prev_subnet == "192.168.0.0/16,10.0.0.0/8,172.16.0.0/12"
    ):
        prev_subnet = default_subnet

    return VpnConfig(
        enabled=True,
        provider=spec.gluetun_provider,
        vpn_type=vpn_type,
        server_countries=server_countries,
        server_regions=server_regions,
        port_forwarding=port_forwarding,
        free_only=free_only,
        firewall_vpn_input_ports=firewall_vpn_input_ports,
        routed_apps=routed_apps,
        outbound_subnets=prev_subnet,
        custom_openvpn_config_path=custom_ovpn_path,
    )


def _prompt_wireguard_credentials(
    spec,
    secrets: RuntimeSecrets,
    console: Console,
) -> None:
    """Prompt for WireGuard credentials, with .conf file import & NordVPN token exchange."""
    if spec.supports_nord_token_exchange:
        method = _ask(
            questionary.select(
                "How would you like to provide your NordVPN WireGuard private key?",
                choices=[
                    Choice(
                        "Fetch automatically from a NordVPN Access Token (easiest)", value="token"
                    ),
                    Choice("Paste WIREGUARD_PRIVATE_KEY directly", value="manual"),
                ],
                style=_STYLE,
            )
        )
        if method == "token":
            while True:
                token = _ask(
                    questionary.password(
                        "Paste your NordVPN Access Token:",
                        validate=lambda v: True if v.strip() else "Token cannot be empty",
                        style=_STYLE,
                    )
                ).strip()
                try:
                    with console.status("Exchanging NordVPN token for WireGuard private key..."):
                        secrets.vpn_wireguard_private_key = fetch_nordvpn_wireguard_key(token)
                    console.print("[green]✓[/green] Retrieved NordVPN WireGuard private key.")
                    return
                except Exception as exc:
                    console.print(f"[red]Failed to fetch key from NordVPN API:[/red] {exc}")
                    retry = _ask(questionary.confirm("Try again?", default=True, style=_STYLE))
                    if not retry:
                        break

    parsed: dict[str, str] = {}
    if spec.wg_needs_addresses or spec.wg_needs_endpoint or spec.id == "protonvpn":
        input_method = _ask(
            questionary.select(
                "How would you like to enter WireGuard settings?",
                choices=[
                    Choice("Paste Private Key / fields manually", value="manual"),
                    Choice(
                        "Import from a downloaded WireGuard .conf file on this server", value="file"
                    ),
                ],
                default="file" if spec.wg_needs_endpoint else "manual",
                style=_STYLE,
            )
        )
        if input_method == "file":
            conf_path = _ask(
                questionary.text(
                    "Path to WireGuard .conf file:",
                    validate=lambda v: (
                        True
                        if v.strip() and Path(v.strip()).expanduser().is_file()
                        else "File not found — enter a valid .conf path"
                    ),
                    style=_STYLE,
                )
            ).strip()
            parsed = parse_wireguard_conf(
                Path(conf_path).expanduser().read_text(encoding="utf-8", errors="ignore")
            )
            if parsed.get("private_key"):
                console.print("[green]✓[/green] Imported WireGuard fields from .conf file.")

    if parsed.get("private_key"):
        secrets.vpn_wireguard_private_key = parsed["private_key"]
    else:
        secrets.vpn_wireguard_private_key = _ask(
            questionary.password(
                "WireGuard Private Key (PrivateKey from your provider config):",
                validate=lambda v: True if v.strip() else "Private key cannot be empty",
                style=_STYLE,
            )
        ).strip()

    if spec.wg_needs_addresses:
        if parsed.get("addresses"):
            secrets.vpn_wireguard_addresses = parsed["addresses"]
        else:
            secrets.vpn_wireguard_addresses = _ask(
                questionary.text(
                    "WireGuard Address CIDR (e.g. 10.64.0.2/32 from your .conf):",
                    validate=lambda v: (
                        True if "/" in v.strip() else "Include CIDR mask (e.g. 10.64.0.2/32)"
                    ),
                    style=_STYLE,
                )
            ).strip()

    if spec.wg_needs_endpoint:
        secrets.vpn_wireguard_public_key = (
            parsed.get("public_key")
            or _ask(
                questionary.text(
                    "WireGuard Server Public Key:",
                    validate=lambda v: True if v.strip() else "Public key cannot be empty",
                    style=_STYLE,
                )
            ).strip()
        )
        secrets.vpn_wireguard_endpoint_ip = (
            parsed.get("endpoint_ip")
            or _ask(
                questionary.text(
                    "WireGuard Server Endpoint IP (numeric IP, e.g. 198.51.100.1):",
                    validate=lambda v: True if v.strip() else "Endpoint IP cannot be empty",
                    style=_STYLE,
                )
            ).strip()
        )
        secrets.vpn_wireguard_endpoint_port = (
            parsed.get("endpoint_port")
            or _ask(
                questionary.text(
                    "WireGuard Server Endpoint Port:",
                    default="51820",
                    validate=lambda v: (
                        True if is_ascii_digits(v.strip()) else "Enter a numeric port"
                    ),
                    style=_STYLE,
                )
            ).strip()
        )

    if spec.wg_optional_preshared_key:
        if parsed.get("preshared_key"):
            secrets.vpn_wireguard_preshared_key = parsed["preshared_key"]
        elif not parsed:
            secrets.vpn_wireguard_preshared_key = _ask(
                questionary.password(
                    "Optional WireGuard Preshared Key (press Enter to skip):",
                    style=_STYLE,
                )
            ).strip()


def _prompt_nas_storage(
    existing_nas: NasConfig | None,
    secrets: RuntimeSecrets,
    console: Console,
) -> NasConfig:
    default_host = existing_nas.host if existing_nas else ""
    while True:
        host: str = _ask(
            questionary.text(
                "Enter your NAS IP address or hostname:",
                default=default_host,
                validate=lambda v: True if v.strip() else "Host/IP cannot be empty",
                style=_STYLE,
            )
        ).strip()

        with console.status(f"Checking connectivity to {host}..."):
            reachable = check_nas_reachable(host)

        if not reachable:
            retry = _ask(
                questionary.confirm(
                    f"Could not reach {host} on NFS/SMB/ICMP. Try a different IP?",
                    default=True,
                    style=_STYLE,
                )
            )
            if retry:
                continue

        discovered: list[NasShare] = []

        # 1. Discover NFS shares
        with console.status(f"Scanning NFS exports on {host}..."):
            nfs_shares, nfs_err = discover_nfs_shares(host)
        if nfs_shares:
            console.print(f"[green]✓[/green] Found {len(nfs_shares)} NFS export(s).")
            discovered.extend(nfs_shares)
        elif nfs_err:
            console.print(f"[dim]NFS scan: {nfs_err}[/dim]")

        # 2. Discover SMB shares (guest first, then optionally with credentials)
        smb_username = existing_nas.smb_username if existing_nas else ""
        smb_guest = True
        with console.status(f"Scanning SMB shares on {host} (guest)..."):
            smb_shares, smb_err = discover_smb_shares(host, guest=True)

        if smb_shares:
            console.print(f"[green]✓[/green] Found {len(smb_shares)} SMB share(s) via guest.")
            discovered.extend(smb_shares)
        else:
            try_auth = _ask(
                questionary.confirm(
                    "Probe SMB shares with a username & password?",
                    default=(not bool(discovered)),
                    style=_STYLE,
                )
            )
            if try_auth:
                smb_guest = False
                smb_username = _ask(
                    questionary.text(
                        "SMB username:",
                        default=smb_username,
                        validate=lambda v: True if v.strip() else "Username required",
                        style=_STYLE,
                    )
                ).strip()
                secrets.smb_password = _ask(questionary.password("SMB password:", style=_STYLE))
                with console.status(f"Scanning SMB shares on {host} as {smb_username}..."):
                    smb_shares, smb_err = discover_smb_shares(
                        host,
                        username=smb_username,
                        password=secrets.smb_password,
                        guest=False,
                    )
                if smb_shares:
                    console.print(
                        f"[green]✓[/green] Found {len(smb_shares)} SMB share(s) as {smb_username}."
                    )
                    discovered.extend(smb_shares)
                elif smb_err:
                    console.print(f"[yellow]![/yellow] SMB scan failed: {smb_err}")

        # Let user choose from discovered shares OR enter manually
        share_choices: list[Choice] = [Choice(title=s.display_label, value=s) for s in discovered]
        share_choices.append(Choice(title="Enter share path manually...", value="MANUAL"))
        share_choices.append(Choice(title="Re-scan / enter a different NAS IP", value="RESCAN"))

        picked = _ask(
            questionary.select(
                f"Select the shared folder on {host} to use for your *arr stack:",
                choices=share_choices,
                style=_STYLE,
            )
        )

        if picked == "RESCAN":
            continue

        if picked == "MANUAL":
            proto = _ask(
                questionary.select(
                    "Protocol:",
                    choices=[
                        Choice("NFS (Recommended for Linux hardlinks)", "nfs"),
                        Choice("SMB / CIFS", "smb"),
                    ],
                    style=_STYLE,
                )
            )
            share_path = _ask(
                questionary.text(
                    "Share path (e.g. /volume1/media for NFS or media for SMB):",
                    validate=lambda v: True if v.strip() else "Share path required",
                    style=_STYLE,
                )
            ).strip()
            selected_share = NasShare(protocol=proto, host=host, share_path=share_path)
        else:
            selected_share = picked

        # If SMB was chosen via guest scan, ask if mount requires auth credentials
        if selected_share.protocol == "smb" and smb_guest:
            needs_creds = _ask(
                questionary.confirm(
                    "Does mounting this SMB share require a username and password?",
                    default=True,
                    style=_STYLE,
                )
            )
            if needs_creds:
                smb_guest = False
                smb_username = _ask(
                    questionary.text(
                        "SMB username:",
                        default=smb_username,
                        validate=lambda v: True if v.strip() else "Username required",
                        style=_STYLE,
                    )
                ).strip()
                secrets.smb_password = _ask(questionary.password("SMB password:", style=_STYLE))

        default_mp = existing_nas.mount_point if existing_nas else str(DEFAULT_NAS_MOUNT_POINT)
        mount_point = _ask(
            questionary.text(
                "Local mount point on this Ubuntu server:",
                default=default_mp,
                validate=validate_host_dir,
                style=_STYLE,
            )
        ).strip()

        default_sub = existing_nas.subfolder if existing_nas else ""
        subfolder = (
            _ask(
                questionary.text(
                    "Optional subfolder inside the NAS share (leave empty to use share root):",
                    default=default_sub,
                    validate=lambda v: (
                        "Subfolder must stay inside the share (no '..')"
                        if has_parent_segment(v)
                        else True
                    ),
                    style=_STYLE,
                )
            )
            .strip()
            .strip("/")
        )

        return NasConfig(
            protocol=selected_share.protocol,
            host=host,
            share_path=selected_share.share_path,
            mount_point=mount_point,
            subfolder=subfolder,
            smb_username=smb_username if selected_share.protocol == "smb" else "",
            smb_guest=smb_guest if selected_share.protocol == "smb" else False,
        )


def _prompt_storage(
    existing: StackState | None,
    apps: list[str],
    secrets: RuntimeSecrets,
    console: Console,
) -> StorageConfig:
    prev = existing.storage if existing else StorageConfig()

    mode = _ask(
        questionary.select(
            "Where do you want to store your media & downloads?",
            choices=[
                Choice(
                    "Local folder on this mini PC",
                    value="local",
                ),
                Choice(
                    "NAS server (auto-discover NFS & SMB shared folders)",
                    value="nas",
                ),
            ],
            default=prev.mode,
            style=_STYLE,
        )
    )

    if mode == "local":
        default_local = prev.local_path or str(default_host_dir(DEFAULT_LOCAL_MEDIA_DIR, "media"))
        local_path = _ask(
            questionary.text(
                "Enter the local folder path for media & downloads:",
                default=default_local,
                validate=validate_host_dir,
                style=_STYLE,
            )
        ).strip()
        return StorageConfig(
            mode="local",
            local_path=local_path,
            nas=None,
            sabnzbd_incomplete_mode="media_root",
            sabnzbd_local_incomplete_path=prev.sabnzbd_local_incomplete_path,
        )

    # NAS mode
    nas_cfg = _prompt_nas_storage(prev.nas, secrets, console)

    incomplete_mode = prev.sabnzbd_incomplete_mode
    local_inc_path = prev.sabnzbd_local_incomplete_path or str(DEFAULT_LOCAL_INCOMPLETE_DIR)
    if "sabnzbd" in apps:
        incomplete_mode = _ask(
            questionary.select(
                "Where should SABnzbd store its 'incomplete' downloads while unpacking?",
                choices=[
                    Choice(
                        "Mini PC local SSD (faster RAR repair/unpack; completed files move to NAS)",
                        value="local_ssd",
                    ),
                    Choice(
                        "NAS share (/data/usenet/incomplete — keeps all download I/O on the NAS)",
                        value="media_root",
                    ),
                ],
                default=incomplete_mode,
                style=_STYLE,
            )
        )
        if incomplete_mode == "local_ssd":
            local_inc_path = _ask(
                questionary.text(
                    "Local SSD folder for SABnzbd incomplete downloads:",
                    default=local_inc_path,
                    validate=validate_host_dir,
                    style=_STYLE,
                )
            ).strip()

    return StorageConfig(
        mode="nas",
        local_path=prev.local_path,
        nas=nas_cfg,
        sabnzbd_incomplete_mode=incomplete_mode,
        sabnzbd_local_incomplete_path=local_inc_path,
    )


def _prompt_apps_leaving_vpn(
    apps_leaving_vpn: list[str],
    existing: StackState,
    secrets: RuntimeSecrets,
    console: Console,
) -> bool:
    """Warn that apps are leaving the VPN; return True to stop all torrents first.

    Raises KeyboardInterrupt when the user cancels to keep the VPN.
    """
    lines = ["[bold yellow]These apps will stop using the VPN:[/bold yellow]"]
    if "qbittorrent" in apps_leaving_vpn:
        lines.append(
            "• [bold]qBittorrent[/bold]: every active or seeding torrent resumes on restart "
            "and announces your [bold]home IP[/bold] to trackers and peers."
        )
    if "prowlarr" in apps_leaving_vpn:
        lines.append(
            "• [bold]Prowlarr[/bold] (and FlareSolverr): indexer searches and .torrent "
            "downloads will come from your [bold]home IP[/bold]."
        )
    console.print(Panel.fit("\n".join(lines), border_style="yellow"))

    if "qbittorrent" not in apps_leaving_vpn:
        if not _ask(questionary.confirm("Continue without the VPN?", default=True, style=_STYLE)):
            raise KeyboardInterrupt("Kept the VPN; nothing was changed.")
        return False

    action = _ask(
        questionary.select(
            "What should happen to your torrents before qBittorrent leaves the VPN?",
            choices=[
                Choice(
                    "Stop all torrents first (Recommended — they stay stopped until you "
                    "resume them in qBittorrent)",
                    value="stop",
                ),
                Choice(
                    "Keep them running (fine for a test install with nothing sensitive)",
                    value="keep",
                ),
                Choice("Cancel — keep the VPN and change nothing", value="cancel"),
            ],
            default="stop",
            style=_STYLE,
        )
    )
    if action == "cancel":
        raise KeyboardInterrupt("Kept the VPN; nothing was changed.")
    if action == "keep":
        return False
    # The password set earlier in this run is not active yet, so ask for the current one.
    secrets.qbittorrent_current_password = _ask(
        questionary.password(
            f"Current qBittorrent Web UI password for '{existing.admin_username}' "
            "(needed to stop the torrents):",
            validate=lambda v: True if v else "Password cannot be empty",
            style=_STYLE,
        )
    )
    return True


def _render_summary(
    result: WizardResult,
    sys_info: SystemInfo,
    console: Console,
) -> None:
    state = result.state
    diff = result.diff

    table = Table(title="Deployment Plan Summary", show_header=True, header_style="bold cyan")
    table.add_column("Setting", style="bold")
    table.add_column("Value")

    table.add_row("Host", f"{sys_info.os_pretty_name} ({sys_info.primary_ip})")
    table.add_row("Selected Apps", ", ".join(APP_REGISTRY[a].name for a in state.apps))
    if state.vpn.enabled:
        routed = (
            ", ".join(APP_REGISTRY[a].name for a in state.vpn.routed_apps if a in state.apps)
            or "None"
        )
        loc = state.vpn.server_countries or state.vpn.server_regions or "Auto"
        pf_note = ", Port Forwarding=ON" if state.vpn.port_forwarding else ""
        free_note = ", Free tier" if state.vpn.free_only else ""
        table.add_row(
            "VPN Kill-Switch (Gluetun)",
            f"{state.vpn.provider} ({state.vpn.vpn_type.upper()}, location={loc}{pf_note}{free_note}) "
            f"→ routing: {routed}",
        )
    else:
        table.add_row("VPN Kill-Switch (Gluetun)", "Disabled (Standard mode)")
    if diff.apps_leaving_vpn:
        leaving = ", ".join(APP_REGISTRY[a].name for a in diff.apps_leaving_vpn)
        table.add_row("Leaving the VPN", f"[yellow]{leaving} (home IP from now on)[/yellow]")
    if "qbittorrent" in diff.apps_leaving_vpn:
        table.add_row(
            "Torrents",
            "[green]Stopped before the switch[/green]"
            if result.stop_torrents_before_vpn_off
            else "[yellow]Kept running (will resume on your home IP)[/yellow]",
        )
    if diff.added_apps and not diff.is_first_install:
        table.add_row("Apps to Add", f"[green]{', '.join(diff.added_apps)}[/green]")
    if diff.removed_apps:
        table.add_row("Apps to Remove", f"[red]{', '.join(diff.removed_apps)}[/red]")

    if state.storage.mode == "nas" and state.storage.nas:
        nas = state.storage.nas
        table.add_row(
            "Storage (NAS)",
            f"{nas.protocol.upper()}://{nas.host}{':' if nas.protocol == 'nfs' else '/'}"
            f"{nas.share_path} → {state.storage.media_root}",
        )
    else:
        table.add_row("Storage (Local)", state.storage.media_root)

    if "sabnzbd" in state.apps:
        inc_desc = (
            f"Mini PC SSD ({state.storage.sabnzbd_local_incomplete_path} → /incomplete)"
            if state.storage.sabnzbd_download_dir_container == "/incomplete"
            else f"Unified storage ({state.storage.media_root}/usenet/incomplete → /data/usenet/incomplete)"
        )
        table.add_row("SABnzbd Incomplete", inc_desc)

    if diff.storage_changed and diff.old_media_root:
        table.add_row(
            "Storage Migration",
            f"{diff.old_media_root} → {diff.new_media_root} (action: {result.migration_action})",
        )

    table.add_row(
        "User / Permissions", f"{state.username} (PUID={state.puid}, PGID={state.pgid}, UMASK=002)"
    )
    auth_desc = (
        f"{state.admin_username} / •••••••• (applied to all selected web apps)"
        if result.secrets.admin_password
        else f"{state.admin_username} (preserving existing passwords)"
    )
    table.add_row("Web UI Login", auth_desc)
    if "homepage" in state.apps:
        table.add_row(
            "Homepage Login",
            f"{state.homepage_username} / ••••••••"
            if result.secrets.homepage_password
            else f"{state.homepage_username} (keeping the saved password)",
        )
    if state.public_access.enabled:
        table.add_row(
            "Public Domain",
            f"{state.public_access.scheme}://<app>.{state.public_access.domain} "
            f"(nginx config: {NGINX_EXAMPLE_FILE})",
        )
    table.add_row("Timezone", state.timezone)
    if "recyclarr" in state.apps and ("radarr" in state.apps or "sonarr" in state.apps):
        table.add_row(
            "TRaSH Preset (Recyclarr)",
            RECYCLARR_PRESETS.get(state.recyclarr_preset, state.recyclarr_preset),
        )
    if "jellyfin" in state.apps:
        hw = (
            "Enabled (/dev/dri)"
            if state.jellyfin_hw_transcoding and sys_info.has_dri
            else "Disabled"
        )
        table.add_row("Jellyfin HW Transcoding", hw)
    if result.secrets.usenet_host:
        ssl_tag = "SSL" if result.secrets.usenet_ssl else "plain"
        table.add_row(
            "SABnzbd Usenet Server",
            f"{result.secrets.usenet_host}:{result.secrets.usenet_port} "
            f"({ssl_tag}, {result.secrets.usenet_connections} connections)",
        )
    if result.secrets.indexers:
        table.add_row(
            "Prowlarr Indexers",
            ", ".join(f"{idx.display_name} ({idx.protocol})" for idx in result.secrets.indexers),
        )

    console.print()
    console.print(table)
    console.print()


def _prompt_indexers(apps: list[str], secrets: RuntimeSecrets) -> None:
    """Optionally prompt for Usenet (SABnzbd) & Torrent (qBittorrent) indexers in Prowlarr."""
    if "prowlarr" not in apps:
        return

    add_idx = _ask(
        questionary.confirm(
            "Configure Usenet / Torrent indexers in Prowlarr now? "
            "(Auto-syncs to Radarr, Sonarr & Lidarr)",
            default=False,
            style=_STYLE,
        )
    )
    if not add_idx:
        return

    usenet_presets = [p for p in _INDEXER_PRESETS if p[2] == "usenet"]
    torrent_presets = [p for p in _INDEXER_PRESETS if p[2] == "torrent"]

    choices: list[Choice | Separator] = []
    choices.append(Separator("── Usenet Indexers (for SABnzbd) ──"))
    for schema_name, display, proto, needs_key, desc in usenet_presets:
        choices.append(
            Choice(
                title=f"{display:<16} {desc}",
                value=(schema_name, display, proto, needs_key),
                checked=False,
            )
        )
    choices.append(Separator("── Torrent Indexers (for qBittorrent) ──"))
    for schema_name, display, proto, needs_key, desc in torrent_presets:
        choices.append(
            Choice(
                title=f"{display:<16} {desc}",
                value=(schema_name, display, proto, needs_key),
                checked=False,
            )
        )

    picked = _ask(
        questionary.checkbox(
            "Select indexers to add to Prowlarr:",
            choices=choices,
            instruction="(↑/↓ move, SPACE to tick [✓] / untick [ ], ENTER to confirm)",
            style=_STYLE,
        )
    )
    for schema_name, display, proto, needs_key in picked:
        custom = schema_name in ("Generic Newznab", "Generic Torznab")
        if custom:
            custom_name = _ask(
                questionary.text(
                    f"Display name for {display}:",
                    validate=lambda v: True if v.strip() else "Name cannot be empty",
                    style=_STYLE,
                )
            ).strip()
            base_url = _ask(
                questionary.text(
                    f"Base URL for {custom_name} (e.g. https://api.example.com):",
                    validate=lambda v: (
                        True if v.strip().startswith("http") else "Enter a valid http(s) URL"
                    ),
                    style=_STYLE,
                )
            ).strip()
            api_key = _ask(
                questionary.password(
                    f"API key for {custom_name}:",
                    validate=lambda v: True if v.strip() else "API key cannot be empty",
                    style=_STYLE,
                )
            ).strip()
            secrets.indexers.append(
                IndexerSpec(
                    schema_name=schema_name,
                    display_name=custom_name,
                    protocol=proto,
                    api_key=api_key,
                    base_url=base_url,
                )
            )
        elif needs_key:
            api_key = _ask(
                questionary.password(
                    f"Enter your {display} API key:",
                    validate=lambda v: True if v.strip() else "API key cannot be empty",
                    style=_STYLE,
                )
            ).strip()
            secrets.indexers.append(
                IndexerSpec(
                    schema_name=schema_name,
                    display_name=display,
                    protocol=proto,
                    api_key=api_key,
                )
            )
        else:
            secrets.indexers.append(
                IndexerSpec(
                    schema_name=schema_name,
                    display_name=display,
                    protocol=proto,
                )
            )


def _prompt_unified_credentials(
    existing: StackState | None,
    apps: list[str],
    secrets: RuntimeSecrets,
) -> str:
    """Prompt once upfront for unified admin username & password across all apps."""
    default_user = existing.admin_username if existing else "admin"
    secrets.admin_username = default_user

    auth_apps = {
        "radarr",
        "sonarr",
        "lidarr",
        "prowlarr",
        "bazarr",
        "sabnzbd",
        "qbittorrent",
        "jellyfin",
    }
    selected_auth_apps = [a for a in apps if a in auth_apps]
    if not selected_auth_apps:
        return default_user

    newly_added_auth = (
        [a for a in selected_auth_apps if a not in existing.apps]
        if existing
        else selected_auth_apps
    )

    if existing is not None:
        update_creds = _ask(
            questionary.confirm(
                "Set or update the unified Web UI username & password for your apps?"
                + (
                    f" (Recommended: newly added {', '.join(newly_added_auth)})"
                    if newly_added_auth
                    else " (No keeps your existing passwords)"
                ),
                default=bool(newly_added_auth),
                style=_STYLE,
            )
        )
        if not update_creds:
            return default_user

    username = _ask(
        questionary.text(
            "Choose a Web UI admin username (used across all selected apps):",
            default=default_user,
            validate=lambda v: True if v.strip() else "Username cannot be empty",
            style=_STYLE,
        )
    ).strip()

    while True:
        password = _ask(
            questionary.password(
                "Choose a Web UI admin password (used across all selected apps):",
                validate=lambda v: True if len(v) >= 6 else "Use at least 6 characters",
                style=_STYLE,
            )
        )
        confirm = _ask(
            questionary.password(
                "Confirm Web UI admin password:",
                style=_STYLE,
            )
        )
        if password == confirm:
            secrets.admin_username = username
            secrets.admin_password = password
            return username
        print("Passwords did not match. Please try again.")


def _prompt_homepage_credentials(
    existing: StackState | None,
    apps: list[str],
    secrets: RuntimeSecrets,
    admin_username: str,
    *,
    caddyfile: Path = HOMEPAGE_CADDYFILE,
) -> str:
    """Ask for the Homepage dashboard login, which must differ from the stack admin login.

    Returns the dashboard username. A saved login can be kept on re-runs, unless its user
    now clashes with the admin user.
    """
    saved_user = caddyfile_username(caddyfile)
    default_user = (
        existing.homepage_username
        if existing and existing.homepage_username
        else default_homepage_username(admin_username)
    )
    if "homepage" not in apps:
        return default_user
    if validate_homepage_username(default_user, admin_username):
        default_user = default_homepage_username(admin_username)

    if saved_user and validate_homepage_username(saved_user, admin_username) is None:
        keep = _ask(
            questionary.confirm(
                f"Keep the Homepage dashboard login for '{saved_user}'?",
                default=True,
                style=_STYLE,
            )
        )
        if keep:
            return saved_user

    print(
        "Homepage shows your API keys and stack status, so it gets its own login, "
        "separate from the *arr admin login."
    )
    username = _ask(
        questionary.text(
            "Choose a Homepage dashboard username:",
            default=default_user,
            validate=lambda v: validate_homepage_username(v.strip(), admin_username) or True,
            style=_STYLE,
        )
    ).strip()

    while True:
        password = _ask(
            questionary.password(
                "Choose a Homepage dashboard password:",
                validate=lambda v: validate_homepage_password(v, secrets.admin_password) or True,
                style=_STYLE,
            )
        )
        confirm = _ask(questionary.password("Confirm Homepage dashboard password:", style=_STYLE))
        if password == confirm:
            secrets.homepage_username = username
            secrets.homepage_password = password
            return username
        print("Passwords did not match. Please try again.")


def _prompt_public_access(existing: StackState | None, apps: list[str]) -> PublicAccessConfig:
    """Optionally set a domain so each web app is reached at <app>.<domain> via a reverse proxy."""
    current = existing.public_access if existing else PublicAccessConfig()
    if not any(app_id in apps for app_id in PUBLIC_WEB_APPS):
        return current
    use_domain = _ask(
        questionary.confirm(
            "Reach the apps through your own domain behind a reverse proxy such as nginx "
            "(e.g. sonarr.example.com)?",
            default=current.enabled,
            style=_STYLE,
        )
    )
    if not use_domain:
        return PublicAccessConfig()
    domain = normalize_domain(
        _ask(
            questionary.text(
                "Base domain (each app gets <app>.<domain>, e.g. home.example.com):",
                default=current.domain,
                validate=lambda v: validate_domain(normalize_domain(v)) or True,
                style=_STYLE,
            )
        )
    )
    scheme = _ask(
        questionary.select(
            "Will the reverse proxy serve HTTP or HTTPS?",
            choices=[
                Choice(
                    title="HTTP (trusted home network only: logins are sent unencrypted)",
                    value="http",
                ),
                Choice(title="HTTPS (certificates on the proxy, e.g. certbot)", value="https"),
            ],
            default=current.scheme,
            style=_STYLE,
        )
    )
    return PublicAccessConfig(domain=domain, scheme=scheme)


def run_wizard(
    sys_info: SystemInfo,
    existing: StackState | None,
    console: Console,
) -> WizardResult:
    """Execute the full interactive TUI wizard and return desired state + actions."""
    mode_banner = (
        "[bold yellow]Existing installation detected[/bold yellow] — "
        "your current settings are pre-selected. Any changes (including Local ↔ NAS storage) "
        "will be applied cleanly."
        if existing
        else "Fresh setup wizard — configures Docker Compose & TRaSH Guides best practices."
    )
    console.print(
        Panel.fit(
            f"[bold cyan]Automated *arr Stack Installer[/bold cyan]\n{mode_banner}",
            border_style="cyan",
        )
    )

    secrets = RuntimeSecrets()

    # 1. Installation mode: Standard vs Gluetun VPN kill-switch
    vpn_enabled = _prompt_vpn_mode(existing)

    # 2. Apps checklist
    apps = _prompt_apps(existing, vpn_enabled=vpn_enabled)

    # 3. Gluetun VPN setup (if VPN mode selected)
    vpn_cfg = (
        _prompt_vpn_config(existing, apps, secrets, sys_info, console)
        if vpn_enabled
        else VpnConfig(enabled=False)
    )

    # 4. Unified Web UI credentials upfront for ALL selected apps
    admin_username = _prompt_unified_credentials(existing, apps, secrets)
    homepage_username = _prompt_homepage_credentials(existing, apps, secrets, admin_username)

    # 5. Storage & NAS discovery
    storage = _prompt_storage(existing, apps, secrets, console)

    # 4. TRaSH / Recyclarr preset
    recyclarr_preset = existing.recyclarr_preset if existing else "hd_1080p"
    if "recyclarr" in apps and ("radarr" in apps or "sonarr" in apps):
        recyclarr_preset = _ask(
            questionary.select(
                "Choose a TRaSH Guides quality profile preset for Recyclarr:",
                choices=[
                    Choice(title=label, value=key) for key, label in RECYCLARR_PRESETS.items()
                ],
                default=recyclarr_preset,
                style=_STYLE,
            )
        )

    # 5. System preferences
    default_tz = existing.timezone if existing else sys_info.timezone
    timezone = (
        _ask(
            questionary.text(
                "Timezone (e.g. Europe/London, America/New_York, Etc/UTC):",
                default=default_tz,
                style=_STYLE,
            )
        ).strip()
        or "Etc/UTC"
    )

    hw_transcoding = existing.jellyfin_hw_transcoding if existing else sys_info.has_dri
    if "jellyfin" in apps and sys_info.has_dri:
        hw_transcoding = _ask(
            questionary.confirm(
                "GPU detected (/dev/dri). Enable hardware transcoding in Jellyfin?",
                default=hw_transcoding,
                style=_STYLE,
            )
        )

    public_access = _prompt_public_access(existing, apps)

    # 6. Optional SABnzbd Usenet server setup (available on both fresh installs & re-runs)
    if "sabnzbd" in apps:
        add_usenet = _ask(
            questionary.confirm(
                "Configure/add a Usenet provider server in SABnzbd now? "
                "(You can also skip and add it later in SABnzbd Web UI)",
                default=False,
                style=_STYLE,
            )
        )
        if add_usenet:
            secrets.usenet_host = _ask(
                questionary.text(
                    "Usenet server host (e.g. news.newshosting.com, news.eweka.nl):",
                    validate=lambda v: True if v.strip() else "Host cannot be empty",
                    style=_STYLE,
                )
            ).strip()
            port_str = _ask(
                questionary.text("Usenet server port:", default="563", style=_STYLE)
            ).strip()
            secrets.usenet_port = int(port_str) if is_ascii_digits(port_str) else 563
            secrets.usenet_ssl = _ask(
                questionary.confirm("Use SSL/TLS?", default=True, style=_STYLE)
            )
            secrets.usenet_username = _ask(
                questionary.text("Usenet username:", style=_STYLE)
            ).strip()
            secrets.usenet_password = _ask(questionary.password("Usenet password:", style=_STYLE))
            conn_str = _ask(
                questionary.text("Max connections:", default="20", style=_STYLE)
            ).strip()
            secrets.usenet_connections = int(conn_str) if is_ascii_digits(conn_str) else 20

    # 7. Optional Prowlarr Usenet & Torrent indexers (e.g. NZBgeek, YTS, etc.)
    _prompt_indexers(apps, secrets)

    new_state = StackState(
        apps=apps,
        storage=storage,
        vpn=vpn_cfg,
        puid=existing.puid if existing else sys_info.default_uid,
        pgid=existing.pgid if existing else sys_info.default_gid,
        username=existing.username if existing else sys_info.default_user,
        admin_username=admin_username,
        homepage_username=homepage_username,
        public_access=public_access,
        timezone=timezone,
        recyclarr_preset=recyclarr_preset,
        jellyfin_hw_transcoding=hw_transcoding and sys_info.has_dri,
        render_gid=sys_info.render_gid,
        video_gid=sys_info.video_gid,
        docker_gid=sys_info.docker_gid,
    )

    diff = diff_states(existing, new_state)

    # 7. Storage migration prompt if moving from one storage location to another
    migration_action: MigrationAction = "skip"
    if diff.storage_changed and diff.old_media_root:
        has_data = directory_has_files(Path(diff.old_media_root))
        if has_data:
            console.print(
                f"\n[bold yellow]Storage location changed:[/bold yellow] "
                f"[cyan]{diff.old_media_root}[/cyan] → [cyan]{diff.new_media_root}[/cyan]"
            )
            migration_action = _ask(
                questionary.select(
                    "Existing files were found in the previous storage folder. How should we migrate them?",
                    choices=[
                        Choice(
                            "Copy with rsync (preserves hardlinks; keeps old copy as backup)",
                            value="copy_keep",
                        ),
                        Choice(
                            "Move with rsync (preserves hardlinks; removes old copy after transfer)",
                            value="move",
                        ),
                        Choice(
                            "Skip copying (start fresh or use media already on the new storage)",
                            value="skip",
                        ),
                    ],
                    default="copy_keep",
                    style=_STYLE,
                )
            )

    # 8. Apps leaving the VPN: warn, and offer to stop torrents so none resume on the home IP
    stop_torrents = False
    if existing is not None and diff.apps_leaving_vpn:
        stop_torrents = _prompt_apps_leaving_vpn(diff.apps_leaving_vpn, existing, secrets, console)

    # 9. Confirm handling of removed apps
    purge_removed = False
    if diff.removed_apps:
        purge_removed = _ask(
            questionary.confirm(
                f"Also delete config folders for removed apps ({', '.join(diff.removed_apps)})? "
                "(No keeps them safe as backups)",
                default=False,
                style=_STYLE,
            )
        )

    result = WizardResult(
        state=new_state,
        secrets=secrets,
        diff=diff,
        migration_action=migration_action,
        purge_removed_configs=purge_removed,
        stop_torrents_before_vpn_off=stop_torrents,
    )

    _render_summary(result, sys_info, console)

    confirmed = _ask(
        questionary.confirm(
            "Proceed with installation and configuration?",
            default=True,
            style=_STYLE,
        )
    )
    if not confirmed:
        raise KeyboardInterrupt("Aborted at confirmation step.")

    return result
