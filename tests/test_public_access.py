"""Tests for the optional public domain (apps reached as <app>.<domain> via a reverse proxy)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from arr_installer import cli
from arr_installer.configurators.homepage import build_homepage_configs
from arr_installer.configurators.sabnzbd import configure_sabnzbd
from arr_installer.models import PublicAccessConfig, RuntimeSecrets, StackState
from arr_installer.public_access import (
    app_url,
    normalize_domain,
    render_nginx_config,
    validate_domain,
    write_nginx_example,
)
from arr_installer.ui import wizard
from pydantic import ValidationError
from rich.console import Console

from tests.factories import SystemInfoFactory
from tests.test_wizard import Script, script  # noqa: F401  (fixture)

QUIET = Console(quiet=True)
APPS = ["homepage", "sonarr", "sabnzbd", "qbittorrent", "recyclarr"]


def _state(domain: str = "home.example.com", scheme: str = "http") -> StackState:
    return StackState(apps=APPS, public_access=PublicAccessConfig(domain=domain, scheme=scheme))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Example.COM", "example.com"),
        ("https://home.example.com/", "home.example.com"),
        ("home.example.com:443/x", "home.example.com"),
        ("example.com.", "example.com"),
    ],
)
def test_normalize_domain(raw: str, expected: str) -> None:
    assert normalize_domain(raw) == expected
    assert PublicAccessConfig(domain=raw).domain == expected


@pytest.mark.parametrize("bad", ["localhost", "exa mple.com", "-a.com", "a..com", "a_b.com"])
def test_rejects_invalid_domains(bad: str) -> None:
    assert validate_domain(normalize_domain(bad))
    with pytest.raises(ValidationError):
        PublicAccessConfig(domain=bad)


def test_off_by_default_and_urls_use_ip() -> None:
    state = StackState(apps=APPS)
    assert not state.public_access.enabled
    assert app_url(state, "sonarr", "10.0.0.5") == "http://10.0.0.5:8989"


def test_urls_use_subdomains_when_set() -> None:
    assert app_url(_state(), "sonarr", "10.0.0.5") == "http://sonarr.home.example.com"
    assert app_url(_state(scheme="https"), "homepage", "ip") == "https://homepage.home.example.com"


def test_homepage_tiles_link_to_public_names() -> None:
    configs = build_homepage_configs(_state(), primary_ip="10.0.0.5", arr_api_keys={"sonarr": "k"})
    hrefs = {
        name: entry.get("href")
        for group in configs["services.yaml"]
        for entries in group.values()
        for item in entries
        for name, entry in item.items()
    }
    assert hrefs["Sonarr"] == "http://sonarr.home.example.com"
    assert hrefs["qBittorrent"] == "http://qbittorrent.home.example.com"
    # Widgets still talk to the apps over the Docker network.
    text = json.dumps(configs["services.yaml"])
    assert "http://sonarr:8989" in text


def test_sabnzbd_allows_its_public_name(tmp_path: Path) -> None:
    (tmp_path / "sabnzbd").mkdir()
    (tmp_path / "sabnzbd" / "sabnzbd.ini").write_text("[misc]\napi_key = k\n", encoding="utf-8")
    calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"status": True})

    configure_sabnzbd(
        _state(),
        RuntimeSecrets(),
        hostname="box",
        primary_ip="10.0.0.5",
        console=QUIET,
        config_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        skip_wait=True,
    )
    whitelist = next(c["value"] for c in calls if c.get("keyword") == "host_whitelist")
    assert "sabnzbd.home.example.com" in whitelist.split(", ")
    assert "10.0.0.5" in whitelist


def test_nginx_config_has_one_server_per_web_app() -> None:
    conf = render_nginx_config(_state(), "10.0.0.5")
    assert conf.count("server {") == 4  # recyclarr has no web UI
    assert "server_name homepage.home.example.com;" in conf
    # Homepage goes to the login proxy port, so the dashboard login still applies.
    assert "proxy_pass http://10.0.0.5:3000;" in conf
    assert "proxy_pass http://10.0.0.5:8081;" in conf
    assert "proxy_set_header Host $host;" in conf
    assert "$arr_connection_upgrade" in conf
    assert "unencrypted" in conf
    assert "certbot --nginx -d homepage.home.example.com" in render_nginx_config(
        _state(scheme="https"), "10.0.0.5"
    )


def test_write_nginx_example_and_remove_when_cleared(tmp_path: Path) -> None:
    path = tmp_path / "nginx" / "arr-stack.conf"
    write_nginx_example(_state(), QUIET, upstream_host="10.0.0.5", path=path, dry_run=True)
    assert not path.exists()
    write_nginx_example(_state(), QUIET, upstream_host="10.0.0.5", path=path)
    assert "sonarr.home.example.com" in path.read_text(encoding="utf-8")
    write_nginx_example(StackState(apps=APPS), QUIET, upstream_host="10.0.0.5", path=path)
    assert not path.exists()


def test_wizard_sets_domain(script: Script) -> None:  # noqa: F811
    script.answer("own domain", True).answer("Base domain", "https://Home.Example.com/")
    script.answer("HTTP or HTTPS", "https")
    cfg = wizard._prompt_public_access(None, APPS)
    assert cfg == PublicAccessConfig(domain="home.example.com", scheme="https")
    domain_prompt = next(p for p in script.asked if "Base domain" in p.message)
    assert domain_prompt.kwargs["validate"]("not a domain") != True  # noqa: E712


def test_wizard_defaults_to_off_and_can_clear(script: Script) -> None:  # noqa: F811
    assert not wizard._prompt_public_access(None, APPS).enabled
    script.answer("own domain", False)
    existing = _state()
    assert not wizard._prompt_public_access(existing, APPS).enabled
    own = next(p for p in script.asked if "own domain" in p.message and p is script.asked[-1])
    assert own.kwargs["default"] is True


def test_wizard_skips_without_web_apps(script: Script) -> None:  # noqa: F811
    wizard._prompt_public_access(None, ["recyclarr"])
    assert script.asked == []


def test_config_file_reads_public_access(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"apps": APPS, "public_access": {"domain": "example.com", "scheme": "https"}}),
        encoding="utf-8",
    )
    result = cli._load_non_interactive(path, None, SystemInfoFactory())
    assert result.state.public_access.domain == "example.com"
    assert result.state.public_access.scheme == "https"
