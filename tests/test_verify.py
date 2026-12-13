"""Post-install verification tests: report logic, VPN tunnel probe, dashboard."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from arr_installer import verify as verify_mod
from arr_installer.verify import (
    VerificationReport,
    VpnVerification,
    check_hardlink_and_atomic_move,
    check_vpn_tunnel,
    run_verification,
)
from hypothesis import given
from hypothesis import strategies as st
from rich.console import Console

from tests.factories import StackStateFactory, VpnConfigFactory
from tests.fakes import FakeRunner

IPINFO_VPN = json.dumps({"ip": "185.1.1.1", "city": "Amsterdam", "country": "NL", "org": "Proton"})


# ---------- report logic

vpn_reports = st.none() | st.builds(
    VpnVerification, healthy=st.booleans(), tunnel_verified=st.booleans()
)


@given(
    mount_ok=st.booleans(),
    hardlink_ok=st.booleans(),
    atomic_ok=st.booleans(),
    health=st.dictionaries(st.sampled_from(["radarr", "sonarr", "jellyfin"]), st.booleans()),
    vpn=vpn_reports,
)
def test_all_critical_ok_matches_definition(
    mount_ok: bool,
    hardlink_ok: bool,
    atomic_ok: bool,
    health: dict[str, bool],
    vpn: VpnVerification | None,
) -> None:
    report = VerificationReport(
        mount_ok=mount_ok,
        hardlink_ok=hardlink_ok,
        atomic_move_ok=atomic_ok,
        app_health=health,
        warnings=[],
        vpn=vpn,
    )
    vpn_ok = vpn is None or (vpn.healthy and vpn.tunnel_verified)
    expected = mount_ok and atomic_ok and all(health.values()) and vpn_ok
    assert report.all_critical_ok is expected
    # Hardlinks are advisory only (SMB cannot hardlink).
    flipped = VerificationReport(
        mount_ok=mount_ok,
        hardlink_ok=not hardlink_ok,
        atomic_move_ok=atomic_ok,
        app_health=health,
        warnings=[],
        vpn=vpn,
    )
    assert flipped.all_critical_ok is expected


# ---------- filesystem checks


def test_hardlink_and_atomic_move_on_local_fs(tmp_path: Path) -> None:
    hardlink_ok, atomic_ok, note = check_hardlink_and_atomic_move(tmp_path)
    assert (hardlink_ok, atomic_ok, note) == (True, True, None)
    leftovers = [p for p in tmp_path.rglob(".arr_verify_*")]
    assert leftovers == []


def test_hardlink_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_link(src: Any, dst: Any) -> None:
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(verify_mod.os, "link", no_link)
    hardlink_ok, atomic_ok, note = check_hardlink_and_atomic_move(tmp_path)
    assert not hardlink_ok and atomic_ok
    assert note is not None and "Hardlinks not supported" in note


def test_atomic_move_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_rename(src: Any, dst: Any) -> None:
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(verify_mod.os, "rename", no_rename)
    hardlink_ok, atomic_ok, note = check_hardlink_and_atomic_move(tmp_path)
    assert hardlink_ok and not atomic_ok
    assert note is not None and "Atomic move failed" in note
    assert not any(tmp_path.rglob(".arr_verify_*")), "source probe file must be cleaned up"


# ---------- VPN tunnel probe


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, fake_runner: FakeRunner) -> FakeRunner:
    monkeypatch.setattr(verify_mod, "run_cmd", fake_runner)
    return fake_runner


@pytest.fixture
def host_ip(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Serve ipinfo.io for the host via MockTransport; configurable per test."""
    cfg: dict[str, Any] = {"response": httpx.Response(200, json={"ip": "81.2.2.2"})}
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        item = cfg["response"]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(
        verify_mod.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler))
    )
    return cfg


@pytest.fixture
def forwarded_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify_mod, "read_gluetun_forwarded_port", lambda: 51413)


def test_vpn_tunnel_verified_via_routed_app(
    runner: FakeRunner, host_ip: dict[str, Any], forwarded_port: None
) -> None:
    runner.on("docker", "inspect", stdout="healthy\n")
    runner.on("docker", "exec", "qbittorrent", stdout=IPINFO_VPN)
    state = StackStateFactory(with_vpn=True, vpn__port_forwarding=True)
    result = check_vpn_tunnel(state)
    assert result == VpnVerification(
        healthy=True,
        tunnel_verified=True,
        vpn_ip="185.1.1.1",
        vpn_location="Amsterdam, NL",
        vpn_org="Proton",
        forwarded_port=51413,
    )
    assert not runner.commands("docker", "exec", "gluetun")


def test_vpn_tunnel_falls_back_to_gluetun_probe(
    runner: FakeRunner, host_ip: dict[str, Any]
) -> None:
    runner.on("docker", "inspect", stdout="running")
    runner.on("docker", "exec", "qbittorrent", stdout="{not json")
    runner.on("docker", "exec", "gluetun", stdout=json.dumps({"ip": "185.1.1.1"}))
    result = check_vpn_tunnel(StackStateFactory(with_vpn=True))
    assert result.tunnel_verified and result.healthy
    assert result.vpn_location == "" and result.forwarded_port is None


def test_vpn_tunnel_skips_routed_apps_not_installed(
    runner: FakeRunner, host_ip: dict[str, Any]
) -> None:
    runner.on("docker", "exec", "gluetun", stdout=json.dumps({"ip": "185.1.1.1"}))
    state = StackStateFactory(
        apps=["radarr"], vpn=VpnConfigFactory(wireguard=True, routed_apps=["qbittorrent"])
    )
    check_vpn_tunnel(state)
    assert [c[2] for c in runner.commands("docker", "exec")] == ["gluetun"]


def test_vpn_tunnel_no_egress_ip(runner: FakeRunner, host_ip: dict[str, Any]) -> None:
    runner.on("docker", "inspect", returncode=1, stdout="")
    runner.on("docker", "exec", returncode=1)
    result = check_vpn_tunnel(StackStateFactory(with_vpn=True))
    assert not result.healthy and not result.tunnel_verified
    assert "Could not query public IP" in result.note


def test_vpn_tunnel_leak_detected(runner: FakeRunner, host_ip: dict[str, Any]) -> None:
    host_ip["response"] = httpx.Response(200, json={"ip": "185.1.1.1"})
    runner.on("docker", "inspect", stdout="healthy")
    runner.on("docker", "exec", stdout=IPINFO_VPN)
    result = check_vpn_tunnel(StackStateFactory(with_vpn=True))
    assert result.healthy and not result.tunnel_verified
    assert "matches host public IP" in result.note


@pytest.mark.parametrize(
    "response",
    [httpx.ConnectError("offline"), httpx.Response(500), httpx.Response(200, text="not json")],
)
def test_vpn_tunnel_host_ip_unavailable_still_verifies(
    runner: FakeRunner, host_ip: dict[str, Any], response: Any
) -> None:
    host_ip["response"] = response
    runner.on("docker", "exec", stdout=IPINFO_VPN)
    assert check_vpn_tunnel(StackStateFactory(with_vpn=True)).tunnel_verified


# ---------- run_verification


@pytest.fixture
def app_health(monkeypatch: pytest.MonkeyPatch) -> dict[int, Any]:
    """Map port -> response (or exception) for the per-app health checks."""
    by_port: dict[int, Any] = {}
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        item = by_port.get(request.url.port or 80, httpx.Response(200))
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(
        verify_mod.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler)),
    )
    return by_port


def _render(state: Any, **kwargs: Any) -> tuple[VerificationReport, str]:
    console = Console(record=True, width=200)
    report = run_verification(state, primary_ip="192.168.1.5", console=console, **kwargs)
    return report, console.export_text()


def test_run_verification_local_all_green(
    tmp_path: Path, app_health: dict[int, Any], runner: FakeRunner
) -> None:
    state = StackStateFactory(
        apps=["radarr", "sabnzbd", "prowlarr", "recyclarr", "homepage", "seerr", "qbittorrent"],
        storage__local_path=str(tmp_path),
    )
    report, out = _render(state)
    assert report.mount_ok and report.hardlink_ok and report.atomic_move_ok
    assert report.vpn is None and report.warnings == []
    assert report.all_critical_ok
    assert "recyclarr" not in report.app_health
    assert "Daily TRaSH sync" in out
    assert "http://192.168.1.5:7878" in out
    assert "Auto TMM" in out
    for hint in ("SABnzbd", "Homepage", "Seerr", "Prowlarr"):
        assert hint in out
    assert runner.calls == []


def test_run_verification_reports_offline_apps(
    tmp_path: Path, app_health: dict[int, Any], runner: FakeRunner
) -> None:
    app_health[7878] = httpx.Response(502)
    app_health[8989] = httpx.ConnectError("refused")
    state = StackStateFactory(apps=["radarr", "sonarr"], storage__local_path=str(tmp_path))
    report, out = _render(state)
    assert report.app_health == {"radarr": False, "sonarr": False}
    assert not report.all_critical_ok
    assert "OFFLINE" in out


def test_run_verification_nas_unmounted(
    tmp_path: Path, app_health: dict[int, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verify_mod, "is_mount_active", lambda mp: False)
    state = StackStateFactory(apps=[], on_nas=True, storage__nas__mount_point=str(tmp_path / "mnt"))
    report, out = _render(state)
    assert not report.mount_ok
    assert any("is not mounted" in w for w in report.warnings)
    assert "FAIL" in out


def test_run_verification_with_vpn(
    tmp_path: Path,
    app_health: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
    runner: FakeRunner,
) -> None:
    vpn = VpnVerification(
        healthy=True,
        tunnel_verified=True,
        vpn_ip="185.1.1.1",
        vpn_location="Amsterdam, NL",
        vpn_org="Proton",
        forwarded_port=51413,
    )
    monkeypatch.setattr(verify_mod, "check_vpn_tunnel", lambda state: vpn)
    state = StackStateFactory(with_vpn=True, storage__local_path=str(tmp_path))
    report, out = _render(state)
    assert report.vpn == vpn and report.all_critical_ok
    assert "VPN IP 185.1.1.1 (Amsterdam, NL) — Proton" in out
    assert "Forwarded port: 51413" in out
    assert "Gluetun VPN kill-switch" in out


def test_run_verification_vpn_failure_adds_warning(
    tmp_path: Path,
    app_health: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
    runner: FakeRunner,
) -> None:
    failed = VpnVerification(healthy=False, tunnel_verified=False, note="no tunnel")
    monkeypatch.setattr(verify_mod, "check_vpn_tunnel", lambda state: failed)
    state = StackStateFactory(with_vpn=True, apps=[], storage__local_path=str(tmp_path))
    report, out = _render(state)
    assert "no tunnel" in report.warnings
    assert not report.all_critical_ok
    assert "Tunnel check failed" in out


def test_run_verification_records_fs_note(
    tmp_path: Path,
    app_health: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
    runner: FakeRunner,
) -> None:
    monkeypatch.setattr(
        verify_mod, "check_hardlink_and_atomic_move", lambda root: (False, True, "no hardlinks")
    )
    state = StackStateFactory(apps=[], storage__local_path=os.fspath(tmp_path))
    report, out = _render(state)
    assert report.warnings == ["no hardlinks"]
    assert "WARN" in out
    assert report.all_critical_ok
