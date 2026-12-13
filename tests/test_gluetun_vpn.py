"""Tests for Gluetun VPN compose generation, .conf parsing, secrets, and configurator routing."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import httpx
import yaml
from arr_installer.configurators.prowlarr import configure_prowlarr
from arr_installer.configurators.qbittorrent import configure_qbittorrent
from arr_installer.configurators.radarr import configure_radarr
from arr_installer.docker.compose import render_compose_yaml
from arr_installer.docker.vpn import (
    build_gluetun_secret_env,
    fetch_nordvpn_wireguard_key,
    parse_wireguard_conf,
    write_gluetun_env_file,
)
from arr_installer.models import RuntimeSecrets, StackState, VpnConfig
from arr_installer.state import diff_states, load_state, save_state
from rich.console import Console


def test_compose_protonvpn_wireguard_with_port_forwarding() -> None:
    state = StackState(
        apps=["radarr", "sonarr", "prowlarr", "qbittorrent"],
        vpn=VpnConfig(
            enabled=True,
            provider="protonvpn",
            vpn_type="wireguard",
            server_countries="Netherlands",
            port_forwarding=True,
            routed_apps=["qbittorrent"],
        ),
    )
    rendered = render_compose_yaml(state)
    doc = yaml.safe_load(rendered)
    services = doc["services"]

    assert "gluetun" in services
    gluetun = services["gluetun"]
    assert "NET_ADMIN" in gluetun["cap_add"]
    assert "/dev/net/tun:/dev/net/tun" in gluetun["devices"]
    assert "8081:8081" in gluetun["ports"]
    assert "9696:9696" not in gluetun["ports"]

    env_list = gluetun["environment"]
    assert "VPN_SERVICE_PROVIDER=protonvpn" in env_list
    assert "VPN_TYPE=wireguard" in env_list
    assert "SERVER_COUNTRIES=Netherlands" in env_list
    assert "VPN_PORT_FORWARDING=on" in env_list
    assert "PORT_FORWARD_ONLY=on" in env_list
    assert any("{{PORTS}}" in item for item in env_list)

    qbit = services["qbittorrent"]
    assert qbit["network_mode"] == "service:gluetun"
    assert qbit["depends_on"]["gluetun"]["condition"] == "service_healthy"
    assert "ports" not in qbit
    assert "networks" not in qbit

    # Prowlarr not routed, keeps normal port & network
    assert "9696:9696" in services["prowlarr"]["ports"]
    assert "network_mode" not in services["prowlarr"]


def test_compose_nordvpn_openvpn_routing_qbit_and_prowlarr() -> None:
    state = StackState(
        apps=["radarr", "prowlarr", "qbittorrent"],
        vpn=VpnConfig(
            enabled=True,
            provider="nordvpn",
            vpn_type="openvpn",
            server_countries="Switzerland",
            port_forwarding=False,
            routed_apps=["qbittorrent", "prowlarr"],
        ),
    )
    doc = yaml.safe_load(render_compose_yaml(state))
    services = doc["services"]
    assert set(services["gluetun"]["ports"]) == {"8081:8081", "9696:9696"}
    assert services["qbittorrent"]["network_mode"] == "service:gluetun"
    assert services["prowlarr"]["network_mode"] == "service:gluetun"
    assert "ports" not in services["prowlarr"]


def test_parse_wireguard_conf() -> None:
    sample = """\
[Interface]
# NAT-PMP (Port Forwarding) = on
PrivateKey = DummyBase64PrivateKey1234567890=
Address = 10.2.0.2/32, fc00::2/128
DNS = 10.2.0.1

[Peer]
PublicKey = DummyServerPublicKey1234567890=
PresharedKey = DummyPsk1234567890=
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = 198.51.100.42:51820
"""
    parsed = parse_wireguard_conf(sample)
    assert parsed["private_key"] == "DummyBase64PrivateKey1234567890="
    assert parsed["addresses"] == "10.2.0.2/32"
    assert parsed["public_key"] == "DummyServerPublicKey1234567890="
    assert parsed["preshared_key"] == "DummyPsk1234567890="
    assert parsed["endpoint_ip"] == "198.51.100.42"
    assert parsed["endpoint_port"] == "51820"
    assert parsed["nat_pmp_hint"] == "on"


def test_gluetun_secrets_env_and_permissions(tmp_path: Path) -> None:
    vpn = VpnConfig(
        enabled=True,
        provider="protonvpn",
        vpn_type="openvpn",
        port_forwarding=True,
    )
    secrets = RuntimeSecrets(
        vpn_openvpn_user="proton_user",
        vpn_openvpn_password="proton_pass",
    )
    env = build_gluetun_secret_env(vpn, secrets)
    assert env == {
        "OPENVPN_USER": "proton_user+pmp",
        "OPENVPN_PASSWORD": "proton_pass",
    }

    env_file = tmp_path / "sec" / ".gluetun.env"
    write_gluetun_env_file(env, path=env_file)
    assert env_file.exists()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "OPENVPN_USER=proton_user+pmp" in env_file.read_text(encoding="utf-8")


def test_state_v1_backwards_compat_and_vpn_diff(tmp_path: Path) -> None:
    # Legacy v1.0 state.json with no "vpn" key loads cleanly with vpn.enabled=False
    v1_path = tmp_path / "state_v1.json"
    v1_path.write_text(
        json.dumps(
            {
                "apps": ["radarr", "qbittorrent"],
                "storage": {"mode": "local", "local_path": "/srv/media"},
            }
        ),
        encoding="utf-8",
    )
    old = load_state(v1_path)
    assert old is not None
    assert old.vpn.enabled is False

    new = StackState(
        apps=["radarr", "qbittorrent"],
        vpn=VpnConfig(enabled=True, provider="nordvpn", vpn_type="openvpn"),
    )
    diff = diff_states(old, new)
    assert diff.vpn_changed is True

    v2_path = tmp_path / "state_v2.json"
    save_state(new, v2_path)
    reloaded = load_state(v2_path)
    assert reloaded == new


def test_configurators_use_gluetun_hostname_and_port_forwarding(tmp_path: Path) -> None:
    # Write a fake forwarded port file for qBittorrent
    (tmp_path / "gluetun").mkdir(parents=True)
    (tmp_path / "gluetun" / "forwarded_port").write_text("45123\n", encoding="utf-8")

    prefs_written: dict[str, Any] = {}

    def qbit_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(200, text="Ok.")
        if request.url.path == "/api/v2/app/setPreferences":
            from urllib.parse import parse_qs

            parsed = parse_qs(request.content.decode())
            prefs_written.update(json.loads(parsed["json"][0]))
            return httpx.Response(200)
        if request.url.path == "/api/v2/torrents/categories":
            return httpx.Response(200, json={})
        return httpx.Response(200)

    configure_qbittorrent(
        RuntimeSecrets(admin_username="admin", admin_password="Password123!"),
        console=Console(quiet=True),
        config_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(qbit_handler)),
        skip_wait=True,
        via_vpn=True,
        vpn_port_forwarding=True,
    )
    assert prefs_written["upnp"] is False
    assert prefs_written["bypass_local_auth"] is True
    assert prefs_written["random_port"] is False
    assert prefs_written["listen_port"] == 45123

    # Verify Radarr & Prowlarr use gluetun hostnames when routed via VPN
    for app in ("radarr", "prowlarr"):
        d = tmp_path / app
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.xml").write_text(
            f"<Config><ApiKey>{app}_k</ApiKey></Config>", encoding="utf-8"
        )

    posted: list[tuple[str, Any]] = []

    def arr_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        if request.method == "POST":
            posted.append((request.url.path, body))
        p = request.url.path
        if (
            p.endswith("/rootfolder")
            or p.endswith("/downloadclient")
            or p.endswith("/applications")
        ):
            return httpx.Response(200, json=[])
        if p.endswith("/config/mediamanagement") or p.endswith("/config/naming"):
            return httpx.Response(200, json={"id": 1})
        if p.endswith("/downloadclient/schema"):
            return httpx.Response(
                200,
                json=[
                    {
                        "implementation": "QBittorrent",
                        "fields": [
                            {"name": "host", "value": ""},
                            {"name": "port", "value": 8080},
                            {"name": "username", "value": ""},
                            {"name": "password", "value": ""},
                            {"name": "movieCategory", "value": ""},
                        ],
                    }
                ],
            )
        if p.endswith("/applications/schema"):
            return httpx.Response(
                200,
                json=[
                    {
                        "implementation": "Radarr",
                        "fields": [
                            {"name": "prowlarrUrl", "value": ""},
                            {"name": "baseUrl", "value": ""},
                            {"name": "apiKey", "value": ""},
                        ],
                    }
                ],
            )
        return httpx.Response(200, json={"id": 1})

    arr_client = httpx.Client(transport=httpx.MockTransport(arr_handler))
    configure_radarr(
        sabnzbd_api_key=None,
        qbittorrent_creds=("admin", "Password123!"),
        qbittorrent_host="gluetun",
        console=Console(quiet=True),
        config_dir=tmp_path,
        client=arr_client,
        skip_wait=True,
    )
    configure_prowlarr(
        arr_api_keys={"radarr": "radarr_k"},
        prowlarr_internal_url="http://gluetun:9696",
        console=Console(quiet=True),
        config_dir=tmp_path,
        client=arr_client,
        skip_wait=True,
    )

    qbit_dc = next(b for p, b in posted if p.endswith("/downloadclient"))
    assert any(f["name"] == "host" and f["value"] == "gluetun" for f in qbit_dc["fields"])
    prowlarr_app = next(b for p, b in posted if p.endswith("/applications"))
    assert any(
        f["name"] == "prowlarrUrl" and f["value"] == "http://gluetun:9696"
        for f in prowlarr_app["fields"]
    )


def test_fetch_nordvpn_wireguard_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/users/credentials"
        return httpx.Response(200, json={"nordlynx_private_key": "NordWgKey123="})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    key = fetch_nordvpn_wireguard_key("fake-token", client=client)
    assert key == "NordWgKey123="
