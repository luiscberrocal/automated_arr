"""Pydantic schemas for every structured record in the installer.

These models replace the dataclasses that used to live in ``models.py``,
``docker/images.py``, ``docker/registry.py``, ``docker/vpn.py``,
``docker/image_check.py``, ``system/ubuntu.py``, ``verify.py`` and ``ui/wizard.py``.
Those modules now import their records from here (``models.py`` re-exports its
names), so existing import paths keep working.

Behaviour that differs from the old dataclasses:

* Fields are validated on construction and on load (including ``Literal`` values).
* Models must be built with keyword arguments; positional arguments are rejected.
* Unknown keyword arguments and unknown state.json keys are ignored instead of raising.
* Secret fields of ``RuntimeSecrets`` and ``IndexerSpec`` are hidden from ``repr``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from arr_installer.constants import DEFAULT_LOCAL_INCOMPLETE_DIR
from arr_installer.parsing import has_parent_segment

StorageMode = Literal["local", "nas"]
NasProtocol = Literal["nfs", "smb"]
IncompleteMode = Literal["media_root", "local_ssd"]
MigrationAction = Literal["copy_keep", "move", "skip"]
VpnType = Literal["wireguard", "openvpn"]
PinStrategy = Literal["label", "semver"]
IndexerProtocol = Literal["usenet", "torrent"]
PublicScheme = Literal["http", "https"]


class Schema(BaseModel):
    """Base for all installer schemas: ignore unknown keys, allow attribute updates.

    Numbers given for string fields are converted (e.g. a JSON port ``6881`` for
    ``firewall_vpn_input_ports``), as the old ``str()``-wrapping loader did.
    """

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)


class FrozenSchema(Schema):
    """Immutable, hashable schema (replaces ``@dataclass(frozen=True)``)."""

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True, frozen=True)


def _secret(description: str) -> Any:
    """A credential field: defaults to an empty string and is never shown in ``repr``."""
    return Field(default="", repr=False, description=description)


# --------------------------------------------------------------------------- #
# Storage / NAS (from models.py)
# --------------------------------------------------------------------------- #


class NasShare(Schema):
    """A single discovered share on a NAS server."""

    protocol: NasProtocol = Field(description="Network file protocol that exposes the share.")
    host: str = Field(description="Hostname or IP address of the NAS server.")
    share_path: str = Field(
        description='Export path for NFS (e.g. "/export/media") or share name for SMB '
        '(e.g. "media").'
    )
    description: str = Field(default="", description="Free-text comment reported by the NAS.")

    @property
    def display_label(self) -> str:
        """Human-readable label for the share picker, flagging NFS as hardlink-friendly."""
        proto = self.protocol.upper()
        hint = " (Recommended for hardlinks)" if self.protocol == "nfs" else ""
        desc = f" — {self.description}" if self.description else ""
        return f"[{proto}] {self.share_path}{desc}{hint}"


class NasConfig(Schema):
    """Persisted NAS mount settings (never stores plaintext passwords)."""

    protocol: NasProtocol = Field(description="Network file protocol used to mount the share.")
    host: str = Field(description="Hostname or IP address of the NAS server.")
    share_path: str = Field(description="NFS export path or SMB share name to mount.")
    mount_point: str = Field(
        default="/mnt/media", description="Local directory where the share is mounted."
    )
    subfolder: str = Field(
        default="",
        description="Optional folder inside the mount used as the media root; empty uses "
        "the mount point itself.",
    )
    smb_username: str = Field(
        default="",
        description="SMB login name; the password lives only in RuntimeSecrets.smb_password.",
    )
    smb_guest: bool = Field(default=False, description="Mount the SMB share as guest.")

    @field_validator("subfolder")
    @classmethod
    def _subfolder_stays_inside_mount(cls, value: str) -> str:
        if has_parent_segment(value):
            raise ValueError("'subfolder' must stay inside the mount point (no '..' segments)")
        return value

    def media_root(self) -> str:
        """Absolute media root: the mount point plus the optional subfolder."""
        base = Path(self.mount_point)
        sub = self.subfolder.strip().strip("/")
        return str(base / sub) if sub else str(base)


class StorageConfig(Schema):
    """Storage configuration for both local and NAS setups."""

    mode: StorageMode = Field(
        default="local", description="Store media on a local disk or on a NAS share."
    )
    local_path: str = Field(default="/srv/media", description="Media root when mode is 'local'.")
    nas: NasConfig | None = Field(
        default=None, description="NAS mount settings; used only when mode is 'nas'."
    )
    sabnzbd_incomplete_mode: IncompleteMode = Field(
        default="media_root",
        description="Where SABnzbd writes incomplete downloads: under the media root, or "
        "on a local SSD to spare the NAS.",
    )
    sabnzbd_local_incomplete_path: str = Field(
        default_factory=lambda: str(DEFAULT_LOCAL_INCOMPLETE_DIR),
        description="Host folder for incomplete downloads when the mode is 'local_ssd'.",
    )

    @field_validator("nas", mode="before")
    @classmethod
    def _nas_must_be_mapping(cls, value: Any) -> Any:
        # Legacy state files may hold a non-dict here; treat it as "no NAS".
        if value is None or isinstance(value, (dict, NasConfig)):
            return value
        return None

    @property
    def media_root(self) -> str:
        """Effective media root on the host for the selected storage mode."""
        if self.mode == "nas" and self.nas is not None:
            return self.nas.media_root()
        return self.local_path

    @property
    def mount_point(self) -> str | None:
        """NAS mount point, or ``None`` for local storage."""
        if self.mode == "nas" and self.nas is not None:
            return self.nas.mount_point
        return None

    @property
    def sabnzbd_download_dir_container(self) -> str:
        """SABnzbd incomplete-download path as seen inside its container."""
        if self.mode == "nas" and self.sabnzbd_incomplete_mode == "local_ssd":
            return "/incomplete"
        return "/data/usenet/incomplete"


# --------------------------------------------------------------------------- #
# VPN (from models.py and docker/vpn.py)
# --------------------------------------------------------------------------- #


class VpnConfig(Schema):
    """Persisted Gluetun VPN settings (never stores private keys or passwords)."""

    enabled: bool = Field(default=False, description="Run Gluetun and route apps through it.")
    provider: str = Field(
        default="protonvpn",
        description="Key into VPN_PROVIDERS; maps to Gluetun's VPN_SERVICE_PROVIDER.",
    )
    vpn_type: VpnType = Field(default="wireguard", description="Tunnel protocol (VPN_TYPE).")
    server_countries: str = Field(
        default="", description="Comma-separated server countries; empty lets Gluetun choose."
    )
    server_regions: str = Field(
        default="", description="Comma-separated server regions, for providers that use them."
    )
    port_forwarding: bool = Field(
        default=False, description="Request a forwarded port from the provider."
    )
    free_only: bool = Field(
        default=False, description="Restrict to free-tier servers (e.g. ProtonVPN Free)."
    )
    firewall_vpn_input_ports: str = Field(
        default="",
        description="Comma-separated static ports opened on the VPN interface; the first "
        "one is used as the torrent listen port.",
    )
    routed_apps: list[str] = Field(
        default_factory=lambda: ["qbittorrent"],
        description="App ids whose traffic goes through the Gluetun container.",
    )
    outbound_subnets: str = Field(
        default="192.168.0.0/16",
        description="LAN CIDRs that stay reachable outside the tunnel (FIREWALL_OUTBOUND_SUBNETS).",
    )
    custom_openvpn_config_path: str = Field(
        default="", description="Path of the custom .ovpn file used by the 'custom_ovpn' provider."
    )

    def routes_app(self, app_id: str) -> bool:
        """True when the VPN is on and *app_id* is routed through it."""
        return self.enabled and app_id in self.routed_apps


class PublicAccessConfig(Schema):
    """Optional access through your own domain, behind a reverse proxy such as nginx.

    Each web app is reached at ``<app id>.<domain>`` (e.g. ``sonarr.example.com``).
    An empty domain turns the feature off: links then use the server IP and port.
    """

    domain: str = Field(
        default="", description="Base domain the apps live under; empty turns this off."
    )
    scheme: PublicScheme = Field(
        default="http", description="Scheme the reverse proxy serves (http or https)."
    )

    @field_validator("domain", mode="before")
    @classmethod
    def _normalize_domain(cls, value: Any) -> Any:
        """Accept 'https://Example.com/' style input; reject anything that is not a hostname."""
        if not isinstance(value, str):
            return value
        from arr_installer.public_access import normalize_domain, validate_domain

        domain = normalize_domain(value)
        error = validate_domain(domain) if domain else None
        if error:
            raise ValueError(error)
        return domain

    @property
    def enabled(self) -> bool:
        """True when a domain is set."""
        return bool(self.domain)


class VpnProviderSpec(FrozenSchema):
    """Declarative metadata for a Gluetun-supported VPN provider."""

    id: str = Field(
        description='Provider key: the Gluetun provider name, or "custom_wg"/"custom_ovpn".'
    )
    gluetun_provider: str = Field(description="Value written to VPN_SERVICE_PROVIDER.")
    display_name: str = Field(description="Label shown in the wizard's provider picker.")
    protocols: tuple[str, ...] = Field(description="Allowed VPN_TYPE values, preferred first.")
    wg_needs_addresses: bool = Field(
        default=False, description="WireGuard requires the interface address (WIREGUARD_ADDRESSES)."
    )
    wg_needs_endpoint: bool = Field(
        default=False, description="WireGuard requires the server public key and endpoint."
    )
    wg_optional_preshared_key: bool = Field(
        default=False, description="WireGuard accepts an optional preshared key."
    )
    supports_port_forwarding: bool = Field(
        default=False, description="Provider can forward a port through Gluetun."
    )
    port_forwarding_protocols: tuple[str, ...] = Field(
        default=(), description="VPN_TYPE values for which port forwarding works."
    )
    supports_free_only: bool = Field(default=False, description="Provider has a free tier.")
    supports_static_input_port: bool = Field(
        default=False, description="Wizard may ask for static inbound ports to open."
    )
    uses_regions: bool = Field(
        default=False, description="Servers are selected by region rather than country."
    )
    supports_nord_token_exchange: bool = Field(
        default=False,
        description="NordVPN access token can be exchanged for WireGuard credentials.",
    )
    credential_hint: str = Field(
        default="", description="Where the user finds the credentials this provider needs."
    )


# --------------------------------------------------------------------------- #
# Runtime secrets (from models.py)
# --------------------------------------------------------------------------- #


class IndexerSpec(Schema):
    """Ephemeral Prowlarr indexer specification (API keys are never saved to state.json)."""

    schema_name: str = Field(
        description='Prowlarr indexer schema, e.g. "NZBgeek", "YTS", "Generic Newznab".'
    )
    display_name: str = Field(description="Name the indexer is given in Prowlarr.")
    protocol: IndexerProtocol = Field(description="Download protocol the indexer serves.")
    api_key: str = _secret("Indexer API key.")
    base_url: str = Field(default="", description="Indexer URL, for generic Newznab/Torznab.")


class RuntimeSecrets(Schema):
    """Ephemeral credentials held in memory only for the current execution."""

    # Stack admin
    admin_username: str = Field(default="admin", description="Admin user for every app's web UI.")
    admin_password: str = _secret("Admin password for every app's web UI.")
    # Homepage dashboard login (kept apart from the stack admin login)
    homepage_username: str = Field(default="", description="Homepage dashboard login user.")
    homepage_password: str = _secret(
        "Homepage dashboard password; empty keeps the saved login, or generates one."
    )
    # NAS
    smb_password: str = _secret("Password for NasConfig.smb_username.")
    # Jellyfin
    jellyfin_username: str = Field(
        default="", description="Jellyfin admin user; empty falls back to admin_username."
    )
    jellyfin_password: str = _secret("Jellyfin admin password; empty falls back to admin_password.")
    # Usenet provider
    usenet_host: str = Field(default="", description="Usenet news server hostname.")
    usenet_port: int = Field(default=563, description="Usenet server port (563 = NNTP over SSL).")
    usenet_ssl: bool = Field(default=True, description="Connect to the Usenet server over SSL.")
    usenet_username: str = Field(default="", description="Usenet account user name.")
    usenet_password: str = _secret("Usenet account password.")
    usenet_connections: int = Field(
        default=20, description="Maximum simultaneous connections SABnzbd opens."
    )
    # Prowlarr
    indexers: list[IndexerSpec] = Field(
        default_factory=list, description="Indexers to add to Prowlarr on this run."
    )
    # VPN: WireGuard
    vpn_wireguard_private_key: str = _secret("WireGuard private key.")
    vpn_wireguard_addresses: str = Field(
        default="", description="WireGuard interface address(es) in CIDR form."
    )
    vpn_wireguard_public_key: str = Field(default="", description="VPN server's WireGuard key.")
    vpn_wireguard_endpoint_ip: str = Field(default="", description="VPN server IP address.")
    vpn_wireguard_endpoint_port: str = Field(default="", description="VPN server UDP port.")
    vpn_wireguard_preshared_key: str = _secret("Optional WireGuard preshared key.")
    # VPN: OpenVPN
    vpn_openvpn_user: str = _secret("OpenVPN / service-credential user name.")
    vpn_openvpn_password: str = _secret("OpenVPN / service-credential password.")
    vpn_custom_openvpn_src: str = Field(
        default="", description="Source .ovpn file to copy into the Gluetun config folder."
    )
    # qBittorrent's password as it is now, to stop torrents before they leave the VPN
    qbittorrent_current_password: str = _secret(
        "qBittorrent Web UI password currently in effect; empty falls back to admin_password."
    )

    @property
    def has_vpn_secrets(self) -> bool:
        """True when any VPN credential was provided on this run."""
        return any(
            [
                self.vpn_wireguard_private_key,
                self.vpn_openvpn_user,
                self.vpn_openvpn_password,
                self.vpn_custom_openvpn_src,
            ]
        )

    @property
    def effective_jellyfin_username(self) -> str:
        """Jellyfin user, falling back to the stack admin user, then 'admin'."""
        return self.jellyfin_username or self.admin_username or "admin"

    @property
    def effective_jellyfin_password(self) -> str:
        """Jellyfin password, falling back to the stack admin password."""
        return self.jellyfin_password or self.admin_password


# --------------------------------------------------------------------------- #
# Persisted stack state and migration diff (from models.py)
# --------------------------------------------------------------------------- #


def _default_apps() -> list[str]:
    return ["radarr", "sonarr", "prowlarr", "sabnzbd", "jellyfin", "recyclarr"]


class StackState(Schema):
    """Full persisted configuration of the *arr stack (written to state.json)."""

    apps: list[str] = Field(
        default_factory=_default_apps, description="Installed app ids, in install order."
    )
    storage: StorageConfig = Field(
        default_factory=StorageConfig, description="Where media and downloads are stored."
    )
    vpn: VpnConfig = Field(default_factory=VpnConfig, description="Gluetun VPN settings.")
    puid: int = Field(default=1000, description="User id the containers run as (PUID).")
    pgid: int = Field(default=1000, description="Group id the containers run as (PGID).")
    username: str = Field(default="ubuntu", description="Host user that owns the stack files.")
    admin_username: str = Field(default="admin", description="Admin user for the app web UIs.")
    homepage_username: str = Field(
        default="dashboard",
        description="User for the Homepage dashboard login; differs from admin_username.",
    )
    public_access: PublicAccessConfig = Field(
        default_factory=PublicAccessConfig,
        description="Optional domain for reaching the apps through a reverse proxy.",
    )
    timezone: str = Field(default="Etc/UTC", description="IANA timezone passed to containers (TZ).")
    recyclarr_preset: str = Field(
        default="hd_1080p", description="Key into RECYCLARR_PRESETS (hd_1080p, uhd_4k, both)."
    )
    jellyfin_hw_transcoding: bool = Field(
        default=True, description="Pass /dev/dri to Jellyfin for hardware transcoding."
    )
    jellyfin_media_readonly: bool = Field(
        default=False, description="Mount the media folder read-only in Jellyfin."
    )
    render_gid: int | None = Field(default=None, description="Host 'render' group id, if any.")
    video_gid: int | None = Field(default=None, description="Host 'video' group id, if any.")
    docker_gid: int | None = Field(default=None, description="Host 'docker' group id, if any.")
    schema_version: int = Field(default=1, description="Version of the state.json layout.")

    @field_validator("apps", mode="before")
    @classmethod
    def _migrate_app_ids(cls, value: Any) -> Any:
        """Rename legacy app ids (jellyseerr -> seerr) and drop duplicates, keeping order."""
        if not isinstance(value, (list, tuple)):
            return value
        renamed = ["seerr" if app == "jellyseerr" else app for app in value]
        return list(dict.fromkeys(renamed))

    @field_validator("vpn", mode="before")
    @classmethod
    def _vpn_must_be_mapping(cls, value: Any) -> Any:
        # Legacy state files may lack a usable "vpn" table; fall back to defaults.
        if isinstance(value, (dict, VpnConfig)):
            return value
        return VpnConfig()

    def to_dict(self) -> dict[str, Any]:
        """Plain-dict form, ready for ``json.dumps``."""
        return self.model_dump(mode="python")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StackState:
        """Load from a state.json payload, tolerating older layouts."""
        # A state file without an "apps" key means no apps installed, not the defaults.
        return cls.model_validate({"apps": [], **data})


class StateDiff(Schema):
    """Differences between a previously installed StackState and a new desired state."""

    is_first_install: bool = Field(description="No previous state.json was found.")
    added_apps: list[str] = Field(default_factory=list, description="Apps to install.")
    removed_apps: list[str] = Field(default_factory=list, description="Apps to remove.")
    storage_changed: bool = Field(default=False, description="Storage mode or media root changed.")
    old_media_root: str | None = Field(
        default=None, description="Previous media root; None on first install."
    )
    new_media_root: str = Field(default="", description="Media root after this run.")
    nas_mount_changed: bool = Field(
        default=False, description="Storage mode or NAS mount settings changed."
    )
    incomplete_mode_changed: bool = Field(
        default=False, description="SABnzbd incomplete-download location changed."
    )
    recyclarr_preset_changed: bool = Field(
        default=False, description="Recyclarr quality preset changed."
    )
    vpn_changed: bool = Field(default=False, description="Any VPN setting changed.")
    apps_leaving_vpn: list[str] = Field(
        default_factory=list,
        description="Installed apps routed through Gluetun before this run but not after it: "
        "from now on they connect from the host's own IP.",
    )

    @property
    def needs_stack_stop_before_storage(self) -> bool:
        """Containers must be stopped before storage is remounted or moved."""
        return (not self.is_first_install) and (
            self.storage_changed or self.nas_mount_changed or self.incomplete_mode_changed
        )

    @property
    def has_any_changes(self) -> bool:
        """True when this run has anything to apply."""
        return any(
            [
                self.is_first_install,
                self.added_apps,
                self.removed_apps,
                self.storage_changed,
                self.nas_mount_changed,
                self.incomplete_mode_changed,
                self.recyclarr_preset_changed,
                self.vpn_changed,
            ]
        )


# --------------------------------------------------------------------------- #
# Docker images and app registry (from docker/images.py, registry.py, image_check.py)
# --------------------------------------------------------------------------- #


class ImagePin(FrozenSchema):
    """One pinned image: repository, explicit tag and how to check for updates."""

    app_id: str = Field(description="App id: the [images.<app_id>] table name in images.toml.")
    image: StrictStr = Field(
        description='Repository without a tag, e.g. "lscr.io/linuxserver/radarr".'
    )
    tag: StrictStr = Field(description="Explicit version tag; 'latest' is not allowed.")
    strategy: PinStrategy = Field(
        default="semver",
        description="How image_check finds newer tags: by semantic version or by image label.",
    )
    major: StrictInt | None = Field(
        default=None, description="Stay on this major version (semver strategy only)."
    )

    @field_validator("image")
    @classmethod
    def _image_has_no_tag(cls, value: str) -> str:
        if not value or ":" in value.rsplit("/", 1)[-1]:
            raise ValueError("'image' must be a repository without a tag")
        return value

    @field_validator("tag")
    @classmethod
    def _tag_is_explicit(cls, value: str) -> str:
        if not value:
            raise ValueError("'tag' is required")
        if value == "latest":
            raise ValueError("'latest' is not allowed; pin an explicit version")
        return value

    @model_validator(mode="after")
    def _major_needs_semver(self) -> ImagePin:
        if self.major is not None and self.strategy != "semver":
            raise ValueError("'major' needs strategy 'semver'")
        return self

    @property
    def ref(self) -> str:
        """Full image reference as written into docker-compose.yml."""
        return f"{self.image}:{self.tag}"


class AppDefinition(FrozenSchema):
    """Declarative metadata for a containerised app in the *arr stack."""

    id: str = Field(description="App id; also the compose service and container name.")
    name: str = Field(description="Display name.")
    description: str = Field(description="One-line summary shown in the app picker.")
    image: str = Field(description="Pinned image reference (repository:tag).")
    port: int | None = Field(description="Web UI port published on the host; None if none.")
    default_selected: bool = Field(
        default=True, description="Pre-selected in the wizard's app picker."
    )
    category: str = Field(
        default="media",
        description="Group: arr, indexer, downloader, player, utility, dashboard or vpn.",
    )
    health_path: str = Field(
        default="/ping", description="HTTP path polled by verify; empty skips the check."
    )
    internal_url: str = Field(
        default="", description="URL other containers use to reach the app on the Docker network."
    )


class CheckResult(Schema):
    """Outcome of comparing one image pin against the newest upstream version."""

    pin: ImagePin = Field(description="The pin that was checked.")
    latest: str | None = Field(
        default=None, description="Newest upstream tag found; None if the lookup failed."
    )
    note: str = Field(default="", description="Extra information for the report.")
    error: str = Field(default="", description="Lookup error message; empty on success.")

    @property
    def stale(self) -> bool:
        """A newer upstream tag exists than the pinned one."""
        return not self.error and self.latest is not None and self.latest != self.pin.tag


# --------------------------------------------------------------------------- #
# Host system detection (from system/ubuntu.py)
# --------------------------------------------------------------------------- #


class SystemInfo(Schema):
    """Detected host system capabilities and defaults."""

    os_pretty_name: str = Field(description="PRETTY_NAME from /etc/os-release.")
    codename: str = Field(description='Ubuntu release codename, e.g. "noble".')
    default_user: str = Field(description="Suggested owner of the stack files.")
    default_uid: int = Field(description="UID of default_user.")
    default_gid: int = Field(description="Primary GID of default_user.")
    timezone: str = Field(description="Host IANA timezone.")
    has_dri: bool = Field(description="/dev/dri exists (GPU available for transcoding).")
    render_gid: int | None = Field(description="'render' group id, if the group exists.")
    video_gid: int | None = Field(description="'video' group id, if the group exists.")
    primary_ip: str = Field(description="Host LAN IP address.")
    hostname: str = Field(description="Host name.")
    docker_gid: int | None = Field(
        default=None, description="'docker' group id, if the group exists."
    )


# --------------------------------------------------------------------------- #
# Post-deployment verification (from verify.py)
# --------------------------------------------------------------------------- #


class VpnVerification(Schema):
    """Result of Gluetun VPN tunnel and IP-isolation verification."""

    healthy: bool = Field(description="Gluetun container reports healthy.")
    tunnel_verified: bool = Field(
        description="Routed containers' public IP differs from the host's."
    )
    vpn_ip: str = Field(default="", description="Public IP seen through the tunnel.")
    vpn_location: str = Field(default="", description="Geolocation of vpn_ip.")
    vpn_org: str = Field(default="", description="Network owner of vpn_ip.")
    forwarded_port: int | None = Field(
        default=None, description="Port forwarded by the provider, if any."
    )
    note: str = Field(default="", description="Explanation when verification is incomplete.")


class VerificationReport(Schema):
    """Results of post-deployment TRaSH Guides verification."""

    mount_ok: bool = Field(description="NAS share is mounted (always True for local storage).")
    hardlink_ok: bool = Field(description="Hardlinks work between download and media folders.")
    atomic_move_ok: bool = Field(
        description="Instant atomic moves work between download and media folders."
    )
    app_health: dict[str, bool] = Field(description="Health-check result per app id.")
    warnings: list[str] = Field(description="Non-fatal problems to show the user.")
    vpn: VpnVerification | None = Field(
        default=None, description="VPN check result; None when the VPN is disabled."
    )

    @property
    def all_critical_ok(self) -> bool:
        """Mount, atomic moves, every app and (if enabled) the VPN tunnel all pass."""
        vpn_ok = self.vpn is None or (self.vpn.healthy and self.vpn.tunnel_verified)
        return self.mount_ok and self.atomic_move_ok and all(self.app_health.values()) and vpn_ok


# --------------------------------------------------------------------------- #
# Interactive wizard output (from ui/wizard.py)
# --------------------------------------------------------------------------- #


class WizardResult(Schema):
    """Output collected from the interactive wizard."""

    state: StackState = Field(description="Desired stack state to apply and persist.")
    secrets: RuntimeSecrets = Field(description="Credentials entered for this run only.")
    diff: StateDiff = Field(description="Changes from the previously installed state.")
    migration_action: MigrationAction = Field(
        default="skip",
        description="What to do with files in the old media root after a storage change.",
    )
    purge_removed_configs: bool = Field(
        default=False, description="Delete config folders of apps being removed."
    )
    stop_torrents_before_vpn_off: bool = Field(
        default=False,
        description="Stop every torrent before qBittorrent leaves the VPN, so none of them "
        "resume from the host's own IP.",
    )
