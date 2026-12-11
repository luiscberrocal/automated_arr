"""Modular registry of supported *arr stack applications."""

from __future__ import annotations

from dataclasses import dataclass

from arr_installer.docker.images import image_ref, load_image_pins

_PINS = load_image_pins()


@dataclass(frozen=True)
class AppDefinition:
    """Declarative metadata for a containerised app in the *arr stack."""

    id: str
    name: str
    description: str
    image: str
    port: int | None
    default_selected: bool = True
    category: str = "media"
    health_path: str = "/ping"
    internal_url: str = ""


APP_REGISTRY: dict[str, AppDefinition] = {
    "radarr": AppDefinition(
        id="radarr",
        name="Radarr",
        description="Movie collection manager & downloader automation",
        image=image_ref(_PINS, "radarr"),
        port=7878,
        default_selected=True,
        category="arr",
        health_path="/ping",
        internal_url="http://radarr:7878",
    ),
    "sonarr": AppDefinition(
        id="sonarr",
        name="Sonarr",
        description="TV series collection manager & downloader automation",
        image=image_ref(_PINS, "sonarr"),
        port=8989,
        default_selected=True,
        category="arr",
        health_path="/ping",
        internal_url="http://sonarr:8989",
    ),
    "lidarr": AppDefinition(
        id="lidarr",
        name="Lidarr",
        description="Music collection manager & downloader automation",
        image=image_ref(_PINS, "lidarr"),
        port=8686,
        default_selected=False,
        category="arr",
        health_path="/ping",
        internal_url="http://lidarr:8686",
    ),
    "prowlarr": AppDefinition(
        id="prowlarr",
        name="Prowlarr",
        description="Central indexer manager syncing to Radarr, Sonarr & Lidarr",
        image=image_ref(_PINS, "prowlarr"),
        port=9696,
        default_selected=True,
        category="indexer",
        health_path="/ping",
        internal_url="http://prowlarr:9696",
    ),
    "sabnzbd": AppDefinition(
        id="sabnzbd",
        name="SABnzbd",
        description="Usenet download client with TRaSH categories & unpack rules",
        image=image_ref(_PINS, "sabnzbd"),
        port=8080,
        default_selected=True,
        category="downloader",
        health_path="/api?mode=version&output=json",
        internal_url="http://sabnzbd:8080",
    ),
    "qbittorrent": AppDefinition(
        id="qbittorrent",
        name="qBittorrent",
        description="Torrent download client (port 8081 — runs alongside SABnzbd)",
        image=image_ref(_PINS, "qbittorrent"),
        port=8081,
        default_selected=False,
        category="downloader",
        health_path="/",
        internal_url="http://qbittorrent:8081",
    ),
    "jellyfin": AppDefinition(
        id="jellyfin",
        name="Jellyfin",
        description="Open-source media server with hardware transcoding (/dev/dri)",
        image=image_ref(_PINS, "jellyfin"),
        port=8096,
        default_selected=True,
        category="player",
        health_path="/health",
        internal_url="http://jellyfin:8096",
    ),
    "recyclarr": AppDefinition(
        id="recyclarr",
        name="Recyclarr",
        description="Official TRaSH Guides sync tool (Quality Profiles & Custom Formats)",
        image=image_ref(_PINS, "recyclarr"),
        port=None,
        default_selected=True,
        category="utility",
        health_path="",
        internal_url="",
    ),
    "bazarr": AppDefinition(
        id="bazarr",
        name="Bazarr",
        description="Automatic subtitle downloader synced to Radarr & Sonarr",
        image=image_ref(_PINS, "bazarr"),
        port=6767,
        default_selected=False,
        category="arr",
        health_path="/",
        internal_url="http://bazarr:6767",
    ),
    "seerr": AppDefinition(
        id="seerr",
        name="Seerr",
        description="Netflix-style media request portal (Jellyseerr successor) for Jellyfin & *arr",
        image=image_ref(_PINS, "seerr"),
        port=5055,
        default_selected=False,
        category="player",
        health_path="/api/v1/status",
        internal_url="http://seerr:5055",
    ),
    "flaresolverr": AppDefinition(
        id="flaresolverr",
        name="FlareSolverr",
        description="Cloudflare challenge proxy auto-linked to Prowlarr indexers",
        image=image_ref(_PINS, "flaresolverr"),
        port=8191,
        default_selected=False,
        category="indexer",
        health_path="/health",
        internal_url="http://flaresolverr:8191",
    ),
    "homepage": AppDefinition(
        id="homepage",
        name="Homepage",
        description="Auto-wired *arr dashboard with live queues, library & system stats",
        image=image_ref(_PINS, "homepage"),
        port=3000,
        default_selected=False,
        category="dashboard",
        health_path="/",
        internal_url="http://homepage:3000",
    ),
    "gluetun": AppDefinition(
        id="gluetun",
        name="Gluetun VPN",
        description="VPN client & firewall kill-switch container (WireGuard / OpenVPN)",
        image=image_ref(_PINS, "gluetun"),
        port=None,
        default_selected=False,
        category="vpn",
        health_path="",
        internal_url="",
    ),
}

APP_ORDER: list[str] = [k for k, v in APP_REGISTRY.items() if v.category != "vpn"]
