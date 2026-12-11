"""factory_boy factories for the installer's Pydantic schemas."""

from __future__ import annotations

import factory
from arr_installer.models import (
    IndexerSpec,
    NasConfig,
    NasShare,
    RuntimeSecrets,
    StackState,
    StateDiff,
    StorageConfig,
    VpnConfig,
)
from arr_installer.system.ubuntu import SystemInfo


class NasShareFactory(factory.Factory):
    class Meta:
        model = NasShare

    protocol = "nfs"
    host = factory.Sequence(lambda n: f"192.168.1.{10 + n % 200}")
    share_path = "/export/media"
    description = ""

    class Params:
        smb = factory.Trait(protocol="smb", share_path="media")


class NasConfigFactory(factory.Factory):
    class Meta:
        model = NasConfig

    protocol = "nfs"
    host = "192.168.1.50"
    share_path = "/export/media"
    mount_point = "/mnt/media"
    subfolder = ""
    smb_username = ""
    smb_guest = False

    class Params:
        smb_guest_share = factory.Trait(protocol="smb", share_path="media", smb_guest=True)
        smb_with_creds = factory.Trait(protocol="smb", share_path="media", smb_username="nasuser")


class StorageConfigFactory(factory.Factory):
    class Meta:
        model = StorageConfig

    mode = "local"
    local_path = "/srv/media"
    nas = None
    sabnzbd_incomplete_mode = "media_root"
    sabnzbd_local_incomplete_path = "/opt/arr-stack/incomplete"

    class Params:
        on_nas = factory.Trait(mode="nas", nas=factory.SubFactory(NasConfigFactory))
        local_ssd_incomplete = factory.Trait(
            mode="nas",
            nas=factory.SubFactory(NasConfigFactory),
            sabnzbd_incomplete_mode="local_ssd",
        )


class VpnConfigFactory(factory.Factory):
    class Meta:
        model = VpnConfig

    enabled = False
    provider = "protonvpn"
    vpn_type = "wireguard"
    server_countries = ""
    server_regions = ""
    port_forwarding = False
    free_only = False
    firewall_vpn_input_ports = ""
    routed_apps = factory.LazyFunction(lambda: ["qbittorrent"])
    outbound_subnets = "192.168.0.0/16"
    custom_openvpn_config_path = ""

    class Params:
        wireguard = factory.Trait(enabled=True, vpn_type="wireguard")
        openvpn = factory.Trait(enabled=True, vpn_type="openvpn")


class IndexerSpecFactory(factory.Factory):
    class Meta:
        model = IndexerSpec

    schema_name = "Generic Newznab"
    display_name = factory.Sequence(lambda n: f"Indexer {n}")
    protocol = "usenet"
    api_key = factory.Sequence(lambda n: f"apikey{n:04d}")
    base_url = "https://indexer.example"


class RuntimeSecretsFactory(factory.Factory):
    class Meta:
        model = RuntimeSecrets

    admin_username = "admin"
    admin_password = "S3cretPassw0rd!"
    indexers = factory.LazyFunction(list)

    class Params:
        wireguard = factory.Trait(
            vpn_wireguard_private_key="wgPrivKey=",
            vpn_wireguard_addresses="10.2.0.2/32",
        )
        openvpn = factory.Trait(vpn_openvpn_user="ovpnuser", vpn_openvpn_password="ovpnpass")


class StackStateFactory(factory.Factory):
    class Meta:
        model = StackState

    apps = factory.LazyFunction(
        lambda: ["radarr", "sonarr", "prowlarr", "sabnzbd", "jellyfin", "recyclarr"]
    )
    storage = factory.SubFactory(StorageConfigFactory)
    vpn = factory.SubFactory(VpnConfigFactory)
    puid = 1000
    pgid = 1000
    username = "ubuntu"
    admin_username = "admin"
    timezone = "Etc/UTC"
    recyclarr_preset = "hd_1080p"

    class Params:
        on_nas = factory.Trait(storage=factory.SubFactory(StorageConfigFactory, on_nas=True))
        with_vpn = factory.Trait(
            apps=factory.LazyFunction(lambda: ["radarr", "sonarr", "prowlarr", "qbittorrent"]),
            vpn=factory.SubFactory(VpnConfigFactory, wireguard=True),
        )


class StateDiffFactory(factory.Factory):
    class Meta:
        model = StateDiff

    is_first_install = False
    added_apps = factory.LazyFunction(list)
    removed_apps = factory.LazyFunction(list)
    new_media_root = "/srv/media"


class SystemInfoFactory(factory.Factory):
    class Meta:
        model = SystemInfo

    os_pretty_name = "Ubuntu 26.04 LTS"
    codename = "resolute"
    default_user = "alice"
    default_uid = 1001
    default_gid = 1001
    timezone = "America/Panama"
    has_dri = False
    render_gid = None
    video_gid = None
    primary_ip = "192.168.7.20"
    hostname = "arrbox"
    docker_gid = 998

    class Params:
        with_gpu = factory.Trait(has_dri=True, render_gid=109, video_gid=44)
