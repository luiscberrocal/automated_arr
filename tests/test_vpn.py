"""Gluetun VPN helper tests: provider lookup, WireGuard parsing, secret env files."""

from __future__ import annotations

import tempfile
from pathlib import Path

import httpx
import pytest
from arr_installer.docker.vpn import (
    VPN_PROVIDERS,
    build_gluetun_secret_env,
    fetch_nordvpn_wireguard_key,
    get_provider_spec,
    install_custom_openvpn_config,
    migrate_legacy_gluetun_env_file,
    parse_wireguard_conf,
    read_gluetun_forwarded_port,
    write_gluetun_env_file,
)
from arr_installer.models import RuntimeSecrets
from hypothesis import example, given
from hypothesis import strategies as st

from tests.factories import RuntimeSecretsFactory, VpnConfigFactory

# ---------- provider specs


@pytest.mark.parametrize("provider", list(VPN_PROVIDERS))
def test_known_provider_lookup(provider: str) -> None:
    spec = get_provider_spec(provider)
    assert spec.id == provider
    assert spec.protocols, "every provider must support at least one protocol"
    assert set(spec.port_forwarding_protocols) <= set(spec.protocols)


def test_custom_provider_resolves_by_vpn_type() -> None:
    assert get_provider_spec("custom", "wireguard").id == "custom_wg"
    assert get_provider_spec("custom", "openvpn").id == "custom_ovpn"


def test_unknown_provider_falls_back_to_custom_wireguard() -> None:
    assert get_provider_spec("totally-unknown").id == "custom_wg"


# ---------- parse_wireguard_conf

PROTON_CONF = """[Interface]
# Key for arr-stack
# NetShield = 0
# Moderate NAT = off
# NAT-PMP (Port Forwarding) = on
# VPN Accelerator = on
PrivateKey = cPrIvAtEkEy=
Address = 10.2.0.2/32, fd00::2/128
DNS = 10.2.0.1

[Peer]
# NL-FREE#123
PublicKey = pUbLiCkEy=
PresharedKey = pSk=
AllowedIPs = 0.0.0.0/0
Endpoint = 185.107.56.1:51820
"""


def test_parse_proton_wireguard_conf() -> None:
    assert parse_wireguard_conf(PROTON_CONF) == {
        "nat_pmp_hint": "on",
        "private_key": "cPrIvAtEkEy=",
        "addresses": "10.2.0.2/32",
        "free_hint": "on",
        "public_key": "pUbLiCkEy=",
        "preshared_key": "pSk=",
        "endpoint_ip": "185.107.56.1",
        "endpoint_port": "51820",
    }


def test_parse_ipv6_only_address_kept() -> None:
    assert parse_wireguard_conf("Address = fd00::2/128")["addresses"] == "fd00::2/128"


def test_parse_bracketed_ipv6_endpoint() -> None:
    parsed = parse_wireguard_conf("Endpoint = [2001:db8::1]:51820")
    assert parsed["endpoint_ip"] == "2001:db8::1"
    assert parsed["endpoint_port"] == "51820"


def test_parse_hostname_endpoint_without_port() -> None:
    assert parse_wireguard_conf("Endpoint = vpn.example.com") == {"endpoint_ip": "vpn.example.com"}


def test_parse_keys_are_case_insensitive_and_values_keep_equals() -> None:
    parsed = parse_wireguard_conf("privatekey=abc==\nPUBLICKEY =  def= ")
    assert parsed == {"private_key": "abc==", "public_key": "def="}


def test_parse_bare_ipv6_endpoint_without_port() -> None:
    parsed = parse_wireguard_conf("Endpoint = 2001:db8::1")
    assert parsed.get("endpoint_ip") == "2001:db8::1"
    assert "endpoint_port" not in parsed


def test_parse_bracketed_ipv6_endpoint_without_port() -> None:
    assert parse_wireguard_conf("Endpoint = [2001:db8::1]") == {"endpoint_ip": "2001:db8::1"}


_key = st.from_regex(r"[A-Za-z0-9+/]{4,44}={0,2}", fullmatch=True)
_ipv4_cidr = st.tuples(*[st.integers(0, 255)] * 4, st.integers(0, 32)).map(
    lambda t: f"{t[0]}.{t[1]}.{t[2]}.{t[3]}/{t[4]}"
)


@given(
    private_key=_key,
    public_key=_key,
    addresses=st.lists(_ipv4_cidr, min_size=1, max_size=3),
    ipv6=st.booleans(),
    host=st.from_regex(r"[a-z][a-z0-9.-]{0,20}", fullmatch=True),
    port=st.integers(1, 65535),
)
def test_parse_wireguard_round_trip(
    private_key: str, public_key: str, addresses: list[str], ipv6: bool, host: str, port: int
) -> None:
    addr_field = ", ".join(addresses + (["fd00::2/128"] if ipv6 else []))
    conf = (
        f"[Interface]\nPrivateKey = {private_key}\nAddress = {addr_field}\n"
        f"[Peer]\nPublicKey = {public_key}\nEndpoint = {host}:{port}\n"
    )
    parsed = parse_wireguard_conf(conf)
    assert parsed["private_key"] == private_key
    assert parsed["public_key"] == public_key
    assert parsed["addresses"] == ",".join(addresses)
    assert parsed["endpoint_ip"] == host
    assert parsed["endpoint_port"] == str(port)


@given(st.text(max_size=500))
def test_parse_wireguard_never_crashes(text: str) -> None:
    parsed = parse_wireguard_conf(text)
    allowed = {
        "private_key",
        "addresses",
        "public_key",
        "preshared_key",
        "endpoint_ip",
        "endpoint_port",
        "nat_pmp_hint",
        "free_hint",
    }
    assert set(parsed) <= allowed


# ---------- build_gluetun_secret_env


def test_wireguard_env_strips_and_omits_blank_values() -> None:
    secrets = RuntimeSecretsFactory(
        vpn_wireguard_private_key=" key ",
        vpn_wireguard_addresses="10.2.0.2/32",
        vpn_wireguard_public_key="pub",
        vpn_wireguard_endpoint_ip="1.2.3.4",
        vpn_wireguard_endpoint_port="51820",
        vpn_wireguard_preshared_key="psk",
        vpn_openvpn_user="ignored",
    )
    env = build_gluetun_secret_env(VpnConfigFactory(wireguard=True), secrets)
    assert env == {
        "WIREGUARD_PRIVATE_KEY": "key",
        "WIREGUARD_ADDRESSES": "10.2.0.2/32",
        "WIREGUARD_PUBLIC_KEY": "pub",
        "WIREGUARD_ENDPOINT_IP": "1.2.3.4",
        "WIREGUARD_ENDPOINT_PORT": "51820",
        "WIREGUARD_PRESHARED_KEY": "psk",
    }


def test_openvpn_env_for_regular_provider() -> None:
    env = build_gluetun_secret_env(
        VpnConfigFactory(openvpn=True, provider="nordvpn", port_forwarding=True),
        RuntimeSecretsFactory(openvpn=True),
    )
    assert env == {"OPENVPN_USER": "ovpnuser", "OPENVPN_PASSWORD": "ovpnpass"}


def test_protonvpn_openvpn_port_forwarding_appends_pmp() -> None:
    vpn = VpnConfigFactory(openvpn=True, provider="protonvpn", port_forwarding=True)
    env = build_gluetun_secret_env(vpn, RuntimeSecretsFactory(openvpn=True))
    assert env["OPENVPN_USER"] == "ovpnuser+pmp"
    already = RuntimeSecretsFactory(vpn_openvpn_user="me+pmp")
    assert build_gluetun_secret_env(vpn, already)["OPENVPN_USER"] == "me+pmp"


_secret_text = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs",)), max_size=12
)


_secret_env_inputs = {
    "vpn_type": st.sampled_from(["wireguard", "openvpn"]),
    "provider": st.sampled_from(list(VPN_PROVIDERS)),
    "port_forwarding": st.booleans(),
    "secrets": st.builds(
        RuntimeSecrets,
        vpn_wireguard_private_key=_secret_text,
        vpn_wireguard_addresses=_secret_text,
        vpn_openvpn_user=_secret_text,
        vpn_openvpn_password=_secret_text,
    ),
}


def _secret_env(
    vpn_type: str, provider: str, port_forwarding: bool, secrets: RuntimeSecrets
) -> dict[str, str]:
    vpn = VpnConfigFactory(
        enabled=True, vpn_type=vpn_type, provider=provider, port_forwarding=port_forwarding
    )
    return build_gluetun_secret_env(vpn, secrets)


@given(**_secret_env_inputs)
def test_secret_env_only_contains_protocol_keys(
    vpn_type: str, provider: str, port_forwarding: bool, secrets: RuntimeSecrets
) -> None:
    env = _secret_env(vpn_type, provider, port_forwarding, secrets)
    prefix = "WIREGUARD_" if vpn_type == "wireguard" else "OPENVPN_"
    assert all(k.startswith(prefix) for k in env)


@example(
    vpn_type="wireguard",
    provider="protonvpn",
    port_forwarding=False,
    secrets=RuntimeSecrets(vpn_wireguard_addresses=" "),
)
@given(**_secret_env_inputs)
def test_secret_env_never_writes_blank_values(
    vpn_type: str, provider: str, port_forwarding: bool, secrets: RuntimeSecrets
) -> None:
    env = _secret_env(vpn_type, provider, port_forwarding, secrets)
    for key, value in env.items():
        if key != "OPENVPN_PASSWORD":
            assert value not in ("", "+pmp"), key


def test_whitespace_openvpn_user_writes_no_bare_pmp_user() -> None:
    env = _secret_env(
        "openvpn",
        "protonvpn",
        True,
        RuntimeSecrets(vpn_openvpn_user="  ", vpn_openvpn_password="p"),
    )
    assert env == {"OPENVPN_PASSWORD": "p"}


def test_secret_env_strips_surrounding_whitespace() -> None:
    env = _secret_env(
        "wireguard", "protonvpn", False, RuntimeSecrets(vpn_wireguard_private_key=" key\n")
    )
    assert env == {"WIREGUARD_PRIVATE_KEY": "key"}


# ---------- env file & custom config


def test_write_gluetun_env_file(tmp_path: Path) -> None:
    path = tmp_path / "etc" / ".gluetun.env"
    write_gluetun_env_file({"A": "1", "B": "two"}, path=path)
    assert path.read_text() == "A=1\nB=two\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert not path.with_suffix(".tmp").exists()


def test_write_empty_gluetun_env_file(tmp_path: Path) -> None:
    path = tmp_path / ".gluetun.env"
    write_gluetun_env_file({}, path=path)
    assert path.read_text() == ""


def test_write_gluetun_env_file_dry_run(tmp_path: Path) -> None:
    path = tmp_path / ".gluetun.env"
    write_gluetun_env_file({"A": "1"}, path=path, dry_run=True)
    assert not path.exists()


def test_write_gluetun_env_tolerates_chmod_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(self: Path, mode: int) -> None:
        raise PermissionError("root-squash")

    monkeypatch.setattr(Path, "chmod", deny)
    path = tmp_path / "x.env"
    write_gluetun_env_file({"A": "1"}, path=path)
    assert path.read_text() == "A=1\n"


def test_migrate_legacy_gluetun_env_file(tmp_path: Path) -> None:
    legacy = tmp_path / "etc" / ".gluetun.env"
    legacy.parent.mkdir()
    legacy.write_text("WIREGUARD_PRIVATE_KEY=abc=\n\nWIREGUARD_ADDRESSES=10.2.0.2/32\n")
    path = tmp_path / "stack" / "secrets" / ".gluetun.env"
    assert migrate_legacy_gluetun_env_file(legacy=legacy, path=path) is True
    # Values keep everything after the first "=" (WireGuard keys end in "=").
    assert path.read_text() == "WIREGUARD_PRIVATE_KEY=abc=\nWIREGUARD_ADDRESSES=10.2.0.2/32\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not legacy.exists()


def test_migrate_legacy_keeps_existing_new_file(tmp_path: Path) -> None:
    legacy = tmp_path / "old.env"
    legacy.write_text("A=old\n")
    path = tmp_path / "new.env"
    path.write_text("A=new\n")
    assert migrate_legacy_gluetun_env_file(legacy=legacy, path=path) is False
    assert path.read_text() == "A=new\n" and legacy.exists()


def test_migrate_legacy_noop_cases(tmp_path: Path) -> None:
    legacy = tmp_path / "old.env"
    path = tmp_path / "new.env"
    assert migrate_legacy_gluetun_env_file(legacy=legacy, path=path) is False
    legacy.write_text("A=1\n")
    assert migrate_legacy_gluetun_env_file(legacy=legacy, path=path, dry_run=True) is False
    assert legacy.exists() and not path.exists()


def test_install_custom_openvpn_config(tmp_path: Path) -> None:
    src = tmp_path / "my.ovpn"
    src.write_text("remote 1.2.3.4 1194\n")
    dst = install_custom_openvpn_config(src, config_dir=tmp_path / "config")
    assert dst == tmp_path / "config" / "gluetun" / "custom.conf"
    assert dst.read_text() == "remote 1.2.3.4 1194\n"
    assert dst.stat().st_mode & 0o777 == 0o600


def test_install_custom_openvpn_config_missing_source(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        install_custom_openvpn_config(tmp_path / "nope.ovpn", config_dir=tmp_path)


def test_install_custom_openvpn_config_dry_run(tmp_path: Path) -> None:
    dst = install_custom_openvpn_config(tmp_path / "nope.ovpn", config_dir=tmp_path, dry_run=True)
    assert not dst.exists()


def test_install_custom_openvpn_tolerates_chmod_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "my.ovpn"
    src.write_text("x")

    def deny(self: Path, mode: int) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "chmod", deny)
    assert install_custom_openvpn_config(src, config_dir=tmp_path / "c").read_text() == "x"


# ---------- forwarded port


def _forwarded_port(raw: str) -> int | None:
    with tempfile.TemporaryDirectory() as tmp:
        pf = Path(tmp) / "gluetun" / "forwarded_port"
        pf.parent.mkdir()
        pf.write_text(raw, encoding="utf-8")
        return read_gluetun_forwarded_port(Path(tmp))


def test_forwarded_port_missing_file(tmp_path: Path) -> None:
    assert read_gluetun_forwarded_port(tmp_path) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("51413\n", 51413), ("0", None), ("", None), ("abc", None), ("-5", None)],
)
def test_forwarded_port_values(raw: str, expected: int | None) -> None:
    assert _forwarded_port(raw) == expected


@given(port=st.integers(1, 65535), pad=st.sampled_from(["", "\n", "  ", " \n"]))
def test_forwarded_port_round_trip(port: int, pad: str) -> None:
    assert _forwarded_port(f"{pad}{port}{pad}") == port


@example(raw="\u00b9")
@given(raw=st.text(max_size=8))
def test_forwarded_port_never_raises(raw: str) -> None:
    result = _forwarded_port(raw)
    assert result is None or result > 0


# ---------- NordVPN token exchange


def test_fetch_nordvpn_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"nordlynx_private_key": " nordkey= "})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert fetch_nordvpn_wireguard_key(" tok ", client=client) == "nordkey="
    assert seen[0].headers["authorization"].startswith("Basic ")
    assert not client.is_closed, "a caller-provided client must not be closed"


def test_fetch_nordvpn_key_missing_key() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(ValueError, match="nordlynx_private_key"):
        fetch_nordvpn_wireguard_key("tok", client=client)


def test_fetch_nordvpn_key_http_error() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(httpx.HTTPStatusError):
        fetch_nordvpn_wireguard_key("tok", client=client)


def test_fetch_nordvpn_key_closes_own_client(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[httpx.Client] = []
    real_client = httpx.Client

    def make_client(**kwargs: object) -> httpx.Client:
        c = real_client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"nordlynx_private_key": "k"})
            )
        )
        created.append(c)
        return c

    monkeypatch.setattr(httpx, "Client", make_client)
    assert fetch_nordvpn_wireguard_key("tok") == "k"
    assert created[0].is_closed
