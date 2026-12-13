"""Constants, paths, and TRaSH Guides templates."""

from pathlib import Path

from arr_installer.paths import resolve_stack_dir

# Resolved once at import: ARR_STACK_DIR (set by --stack-dir), the last install, or /opt/arr-stack.
STACK_DIR = resolve_stack_dir()
CONFIG_DIR = STACK_DIR / "config"
STATE_FILE = STACK_DIR / "state.json"
COMPOSE_FILE = STACK_DIR / "docker-compose.yml"
ENV_FILE = STACK_DIR / ".env"
DEFAULT_LOCAL_INCOMPLETE_DIR = STACK_DIR / "incomplete"
DEFAULT_LOCAL_MEDIA_DIR = Path("/srv/media")
DEFAULT_NAS_MOUNT_POINT = Path("/mnt/media")

SMB_CREDENTIALS_DIR = Path("/etc/arr-stack")
SMB_CREDENTIALS_FILE = SMB_CREDENTIALS_DIR / ".smbcredentials"
JELLYFIN_API_KEY_FILE = SMB_CREDENTIALS_DIR / ".jellyfin_apikey"
# Gluetun secrets live in the stack directory, not /etc: snap Docker cannot read /etc.
SECRETS_DIR = STACK_DIR / "secrets"
GLUETUN_ENV_FILE = SECRETS_DIR / ".gluetun.env"
# Where installers before the snap Docker fix kept it; moved on the next run.
LEGACY_GLUETUN_ENV_FILE = SMB_CREDENTIALS_DIR / ".gluetun.env"
# Homepage has no login of its own: a Caddy proxy in front of it asks for one.
HOMEPAGE_AUTH_DIR = CONFIG_DIR / "homepage-auth"
HOMEPAGE_CADDYFILE = HOMEPAGE_AUTH_DIR / "Caddyfile"
# Password the installer generated when none was given (unattended runs only).
HOMEPAGE_PASSWORD_FILE = SECRETS_DIR / ".homepage_password"
DEFAULT_HOMEPAGE_USERNAME = "dashboard"
# Starting-point nginx config written when a public domain is set.
NGINX_EXAMPLE_FILE = STACK_DIR / "nginx" / "arr-stack.conf"

FSTAB_PATH = Path("/etc/fstab")
FSTAB_BEGIN_MARKER = "# BEGIN ARR-STACK MANAGED MOUNT"
FSTAB_END_MARKER = "# END ARR-STACK MANAGED MOUNT"

DOCKER_DROPIN_DIR = Path("/etc/systemd/system/docker.service.d")
DOCKER_MOUNT_DROPIN = DOCKER_DROPIN_DIR / "arr-mounts.conf"
SNAP_DOCKER_DROPIN_DIR = Path("/etc/systemd/system/snap.docker.dockerd.service.d")
SNAP_DOCKER_MOUNT_DROPIN = SNAP_DOCKER_DROPIN_DIR / "arr-mounts.conf"

DOCKER_NETWORK = "arr_net"

# Apps the wizard can route through Gluetun, in the order it lists them.
# FlareSolverr is not here: it follows Prowlarr.
VPN_ROUTABLE_APPS = ("qbittorrent", "prowlarr")

# TRaSH Guides recommended sub-directories under the unified /data root
TRASH_SUBDIRS = [
    "usenet/incomplete",
    "usenet/complete",
    "usenet/complete/movies",
    "usenet/complete/tv",
    "usenet/complete/music",
    "torrents/incomplete",
    "torrents/complete",
    "torrents/complete/movies",
    "torrents/complete/tv",
    "torrents/complete/music",
    "media/movies",
    "media/tv",
    "media/music",
]

# TRaSH Guides Jellyfin-compatible naming schemes
# Reference: https://trash-guides.info/Radarr/Radarr-recommended-naming-scheme/
RADARR_TRASH_NAMING = {
    "renameMovies": True,
    "replaceIllegalCharacters": True,
    "colonReplacementFormat": "smart",
    "standardMovieFormat": (
        "{Movie CleanTitle} {(Release Year)} [imdbid-{ImdbId}] - "
        "{[Edition Tags]}{[Custom Formats]}{[Quality Full]}{[MediaInfo 3D]}"
        "{[MediaInfo VideoDynamicRangeType]}{[Mediainfo AudioCodec}"
        "{ Mediainfo AudioChannels]}{[Mediainfo VideoCodec]}{-Release Group}"
    ),
    "movieFolderFormat": "{Movie CleanTitle} ({Release Year}) [imdbid-{ImdbId}]",
}

# Reference: https://trash-guides.info/Sonarr/Sonarr-recommended-naming-scheme/
SONARR_TRASH_NAMING = {
    "renameEpisodes": True,
    "replaceIllegalCharacters": True,
    "multiEpisodeStyle": 5,  # Prefixed Range (S01E01-E03)
    "standardEpisodeFormat": (
        "{Series TitleYear} - S{season:00}E{episode:00} - {Episode CleanTitle} "
        "{[Custom Formats]}{[Quality Full]}{[Mediainfo VideoDynamicRangeType]}"
        "{[Mediainfo AudioCodec}{ Mediainfo AudioChannels]}"
        "{[MediaInfo VideoCodec]}{-Release Group}"
    ),
    "dailyEpisodeFormat": (
        "{Series TitleYear} - {Air-Date} - {Episode CleanTitle} "
        "{[Custom Formats]}{[Quality Full]}{[Mediainfo VideoDynamicRangeType]}"
        "{[Mediainfo AudioCodec}{ Mediainfo AudioChannels]}"
        "{[MediaInfo VideoCodec]}{-Release Group}"
    ),
    "animeEpisodeFormat": (
        "{Series TitleYear} - S{season:00}E{episode:00} - {absolute:000} - "
        "{Episode CleanTitle} {[Custom Formats]}{[Quality Full]}"
        "{[Mediainfo VideoDynamicRangeType]}{[Mediainfo AudioCodec}"
        "{ Mediainfo AudioChannels]}{[MediaInfo VideoCodec]}{-Release Group}"
    ),
    "seriesFolderFormat": "{Series TitleYear} [tvdbid-{TvdbId}]",
    "seasonFolderFormat": "Season {season:00}",
    "specialsFolderFormat": "Specials",
}

# Clean Jellyfin-compatible Lidarr naming
LIDARR_TRASH_NAMING = {
    "renameTracks": True,
    "replaceIllegalCharacters": True,
    "standardTrackFormat": (
        "{Album Title} ({Release Year})/{Artist Name} - {Album Title} - {track:00} - {Track Title}"
    ),
    "multiDiscTrackFormat": (
        "{Album Title} ({Release Year})/Disc {medium:00}/{Artist Name} - "
        "{Album Title} - {medium:00}-{track:00} - {Track Title}"
    ),
    "artistFolderFormat": "{Artist Name}",
}

# TRaSH Guides SABnzbd unwanted extensions
SABNZBD_UNWANTED_EXTENSIONS = [
    "exe",
    "com",
    "bat",
    "cmd",
    "scr",
    "vbs",
    "js",
    "lnk",
    "url",
    "pif",
    "reg",
    "msi",
    "dll",
]

RECYCLARR_PRESETS = {
    "hd_1080p": "1080p HD Bluray + WEB (Recommended for most setups)",
    "uhd_4k": "4K UHD Bluray + WEB (2160p HDR/DV)",
    "both": "Both 1080p & 4K Profiles (HD Bluray + WEB and UHD Bluray + WEB)",
}
