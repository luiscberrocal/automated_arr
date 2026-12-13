"""CLI orchestration tests: every side-effecting collaborator is replaced with a recorder."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from arr_installer import cli
from arr_installer.models import StackState, StorageConfig
from arr_installer.state import diff_states
from arr_installer.system import snap_docker
from arr_installer.ui.wizard import WizardResult
from arr_installer.verify import VerificationReport
from rich.console import Console

from tests.factories import (
    NasConfigFactory,
    RuntimeSecretsFactory,
    StackStateFactory,
    StateDiffFactory,
    VpnConfigFactory,
)

QUIET = Console(quiet=True)

SYS_INFO = SimpleNamespace(
    codename="resolute",
    default_uid=1001,
    default_gid=1002,
    default_user="alice",
    render_gid=109,
    video_gid=44,
    primary_ip="192.168.7.20",
    hostname="arrbox",
)


class Recorder:
    """Callable that records its calls and returns a configurable value."""

    def __init__(self, name: str, log: list[str], returns: Any = None) -> None:
        self.name = name
        self.log = log
        self.returns = returns
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        self.log.append(self.name)
        if isinstance(self.returns, BaseException):
            raise self.returns
        return self.returns


@pytest.fixture
def deps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    log: list[str] = []
    returns: dict[str, Any] = {
        "get_docker_gid": 998,
        "configure_sabnzbd": "sabkey",
        "configure_qbittorrent": ("admin", "qbpw"),
        "configure_radarr": "radarrkey",
        "configure_sonarr": "sonarrkey",
        "configure_lidarr": "lidarrkey",
        "configure_prowlarr": "prowlarrkey",
        "configure_bazarr": "bazarrkey",
        "build_gluetun_secret_env": {"WIREGUARD_PRIVATE_KEY": "k"},
        "run_verification": VerificationReport(
            mount_ok=True, hardlink_ok=True, atomic_move_ok=True, app_health={}, warnings=[]
        ),
    }
    names = [
        "ensure_system_packages",
        "ensure_docker_installed",
        "get_docker_gid",
        "compose_down",
        "apply_nas_mount",
        "ensure_trash_directories",
        "migrate_storage_data",
        "install_custom_openvpn_config",
        "build_gluetun_secret_env",
        "write_gluetun_env_file",
        "write_compose_files",
        "compose_up",
        "configure_sabnzbd",
        "configure_qbittorrent",
        "configure_radarr",
        "configure_sonarr",
        "configure_lidarr",
        "wait_for_http",
        "configure_prowlarr",
        "configure_bazarr",
        "configure_recyclarr",
        "configure_jellyfin",
        "configure_homepage",
        "write_homepage_auth",
        "save_state",
        "write_stack_dir_pointer",
        "run_verification",
        "stop_all_torrents",
    ]
    rec = SimpleNamespace(log=log, tmp=tmp_path)
    for name in names:
        r = Recorder(name, log, returns.get(name))
        setattr(rec, name, r)
        monkeypatch.setattr(cli, name, r)
    rec.gluetun_env = tmp_path / ".gluetun.env"
    rec.config_dir = tmp_path / "config"
    monkeypatch.setattr(cli, "GLUETUN_ENV_FILE", rec.gluetun_env)
    rec.legacy_gluetun_env = tmp_path / "etc" / ".gluetun.env"
    monkeypatch.setattr(cli, "LEGACY_GLUETUN_ENV_FILE", rec.legacy_gluetun_env)
    monkeypatch.setattr(cli, "CONFIG_DIR", rec.config_dir)
    return rec


def _result(
    state: StackState | None = None, existing: StackState | None = None, **kwargs: Any
) -> WizardResult:
    state = state or StackStateFactory()
    return WizardResult(
        state=state,
        secrets=kwargs.pop("secrets", RuntimeSecretsFactory()),
        diff=kwargs.pop("diff", diff_states(existing, state)),
        **kwargs,
    )


# ---------- execute_deployment


def test_first_install_runs_all_phases_in_order(deps: SimpleNamespace) -> None:
    state = StackStateFactory(
        apps=[
            "sabnzbd",
            "qbittorrent",
            "radarr",
            "sonarr",
            "lidarr",
            "flaresolverr",
            "prowlarr",
            "bazarr",
            "recyclarr",
            "jellyfin",
            "seerr",
            "homepage",
        ]
    )
    rc = cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)
    assert rc == 0
    assert state.docker_gid == 998
    assert deps.log == [
        "ensure_system_packages",
        "ensure_docker_installed",
        "get_docker_gid",
        "ensure_trash_directories",
        "write_homepage_auth",
        "write_compose_files",
        "compose_up",
        "configure_sabnzbd",
        "configure_qbittorrent",
        "configure_radarr",
        "configure_sonarr",
        "configure_lidarr",
        "wait_for_http",
        "configure_prowlarr",
        "configure_bazarr",
        "configure_recyclarr",
        "configure_jellyfin",
        "wait_for_http",
        "configure_homepage",
        "save_state",
        "write_stack_dir_pointer",
        "run_verification",
    ]
    prowlarr_kwargs = deps.configure_prowlarr.calls[0][1]
    # The same dict is later extended with Prowlarr's own key.
    assert prowlarr_kwargs["arr_api_keys"] == {
        "radarr": "radarrkey",
        "sonarr": "sonarrkey",
        "lidarr": "lidarrkey",
        "prowlarr": "prowlarrkey",
    }
    assert prowlarr_kwargs["flaresolverr_url"] == "http://flaresolverr:8191"
    assert prowlarr_kwargs["prowlarr_internal_url"] == "http://prowlarr:9696"
    radarr_kwargs = deps.configure_radarr.calls[0][1]
    assert radarr_kwargs["sabnzbd_api_key"] == "sabkey"
    assert radarr_kwargs["qbittorrent_creds"] == ("admin", "qbpw")
    assert radarr_kwargs["qbittorrent_host"] == "qbittorrent"
    assert radarr_kwargs["admin_creds"] == ("admin", "S3cretPassw0rd!")
    homepage_kwargs = deps.configure_homepage.calls[0][1]
    assert homepage_kwargs["bazarr_api_key"] == "bazarrkey"


def test_failed_verification_returns_1(deps: SimpleNamespace) -> None:
    deps.run_verification.returns = VerificationReport(
        mount_ok=False, hardlink_ok=True, atomic_move_ok=True, app_health={}, warnings=[]
    )
    assert cli.execute_deployment(_result(), None, SYS_INFO, QUIET) == 1


def test_dry_run_stops_before_api_configuration(deps: SimpleNamespace) -> None:
    rc = cli.execute_deployment(_result(), None, SYS_INFO, QUIET, dry_run=True)
    assert rc == 0
    assert deps.log[-1] == "compose_up"
    assert "save_state" not in deps.log
    assert all(kw["dry_run"] for _, kw in deps.compose_up.calls)


def test_existing_docker_gid_is_kept(deps: SimpleNamespace) -> None:
    state = StackStateFactory(docker_gid=500)
    cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)
    assert state.docker_gid == 500
    assert "get_docker_gid" not in deps.log


def test_storage_migration_stops_stack_and_remounts(deps: SimpleNamespace) -> None:
    existing = StackStateFactory()
    state = StackStateFactory(on_nas=True)
    result = _result(state, existing, migration_action="move")
    cli.execute_deployment(result, existing, SYS_INFO, QUIET)

    assert deps.log.index("compose_down") < deps.log.index("apply_nas_mount")
    nas_args, nas_kwargs = deps.apply_nas_mount.calls[0]
    assert nas_args[0] == state.storage.nas
    assert nas_kwargs["old_mount_point"] is None
    mig_args, _ = deps.migrate_storage_data.calls[0]
    assert mig_args[:3] == ("/srv/media", "/mnt/media", "move")


def test_switching_back_to_local_clears_nas(deps: SimpleNamespace) -> None:
    existing = StackStateFactory(on_nas=True)
    state = StackStateFactory()
    cli.execute_deployment(_result(state, existing), existing, SYS_INFO, QUIET)
    nas_args, nas_kwargs = deps.apply_nas_mount.calls[0]
    assert nas_args[0] is None
    assert nas_kwargs["old_mount_point"] == "/mnt/media"


def test_vpn_change_on_reinstall_stops_stack(deps: SimpleNamespace) -> None:
    existing = StackStateFactory(apps=["qbittorrent"])
    state = StackStateFactory(with_vpn=True, apps=["qbittorrent"])
    cli.execute_deployment(
        _result(state, existing, secrets=RuntimeSecretsFactory(admin_password="")),
        existing,
        SYS_INFO,
        QUIET,
    )
    assert "compose_down" in deps.log
    assert "configure_qbittorrent" not in deps.log, "existing qBittorrent is preserved"
    assert deps.write_gluetun_env_file.calls[0][0][0] == {"WIREGUARD_PRIVATE_KEY": "k"}


def _leaving_vpn(**kwargs: Any) -> tuple[WizardResult, StackState]:
    existing = StackStateFactory(
        apps=["qbittorrent"], vpn=VpnConfigFactory(wireguard=True), admin_username="boss"
    )
    state = StackStateFactory(apps=["qbittorrent"], admin_username="boss")
    return _result(state, existing, **kwargs), existing


def test_leaving_vpn_stops_torrents_before_stack_goes_down(deps: SimpleNamespace) -> None:
    secrets = RuntimeSecretsFactory(qbittorrent_current_password="old", admin_password="new")
    result, existing = _leaving_vpn(secrets=secrets, stop_torrents_before_vpn_off=True)
    cli.execute_deployment(result, existing, SYS_INFO, QUIET)
    assert deps.log.index("stop_all_torrents") < deps.log.index("compose_down")
    assert deps.stop_all_torrents.calls[0][0] == ("boss", ["old", "new"])


def test_leaving_vpn_aborts_when_torrents_cannot_be_stopped(deps: SimpleNamespace) -> None:
    deps.stop_all_torrents.returns = RuntimeError("Could not log in")
    result, existing = _leaving_vpn(stop_torrents_before_vpn_off=True)
    with pytest.raises(RuntimeError, match="still behind the VPN"):
        cli.execute_deployment(result, existing, SYS_INFO, QUIET)
    assert "compose_down" not in deps.log and "compose_up" not in deps.log


def test_leaving_vpn_with_torrents_kept_running(deps: SimpleNamespace) -> None:
    result, existing = _leaving_vpn(stop_torrents_before_vpn_off=False)
    cli.execute_deployment(result, existing, SYS_INFO, QUIET)
    assert "stop_all_torrents" not in deps.log
    assert "compose_up" in deps.log


def test_leaving_vpn_dry_run_does_not_stop_torrents(deps: SimpleNamespace) -> None:
    result, existing = _leaving_vpn(stop_torrents_before_vpn_off=True)
    cli.execute_deployment(result, existing, SYS_INFO, QUIET, dry_run=True)
    assert "stop_all_torrents" not in deps.log


def test_vpn_routing_changes_internal_hosts(deps: SimpleNamespace) -> None:
    vpn = VpnConfigFactory(
        wireguard=True,
        port_forwarding=True,
        routed_apps=["qbittorrent", "prowlarr"],
        firewall_vpn_input_ports=" 51413 , 6881",
    )
    state = StackStateFactory(apps=["qbittorrent", "radarr", "prowlarr", "flaresolverr"], vpn=vpn)
    cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)
    assert deps.configure_prowlarr.calls[0][1]["flaresolverr_url"] == "http://localhost:8191"
    qbit_kwargs = deps.configure_qbittorrent.calls[0][1]
    assert qbit_kwargs["via_vpn"] is True
    assert qbit_kwargs["vpn_port_forwarding"] is True
    assert qbit_kwargs["static_listen_port"] == 51413
    assert deps.configure_radarr.calls[0][1]["qbittorrent_host"] == "gluetun"
    assert deps.configure_prowlarr.calls[0][1]["prowlarr_internal_url"] == "http://gluetun:9696"


def test_non_numeric_input_port_is_ignored(deps: SimpleNamespace) -> None:
    vpn = VpnConfigFactory(wireguard=True, firewall_vpn_input_ports="abc")
    state = StackStateFactory(apps=["qbittorrent"], vpn=vpn)
    cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)
    assert deps.configure_qbittorrent.calls[0][1]["static_listen_port"] is None


def test_unicode_digit_input_port_is_ignored(deps: SimpleNamespace) -> None:
    vpn = VpnConfigFactory(wireguard=True, firewall_vpn_input_ports="²")
    state = StackStateFactory(apps=["qbittorrent"], vpn=vpn)
    cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)
    assert deps.configure_qbittorrent.calls[0][1]["static_listen_port"] is None


def test_custom_openvpn_config_installed(deps: SimpleNamespace) -> None:
    state = StackStateFactory(vpn=VpnConfigFactory(openvpn=True, provider="custom"))
    secrets = RuntimeSecretsFactory(vpn_custom_openvpn_src="/home/alice/vpn.ovpn")
    cli.execute_deployment(_result(state, secrets=secrets), None, SYS_INFO, QUIET)
    assert deps.install_custom_openvpn_config.calls[0][0] == (Path("/home/alice/vpn.ovpn"),)


def test_custom_openvpn_without_secrets_writes_empty_env(deps: SimpleNamespace) -> None:
    deps.build_gluetun_secret_env.returns = {}
    state = StackStateFactory(vpn=VpnConfigFactory(openvpn=True, provider="custom"))
    cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)
    assert deps.write_gluetun_env_file.calls[0][0] == ({},)


def test_vpn_without_any_credentials_fails(deps: SimpleNamespace) -> None:
    deps.build_gluetun_secret_env.returns = {}
    state = StackStateFactory(with_vpn=True)
    with pytest.raises(RuntimeError, match="does not exist"):
        cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)


def test_vpn_reuses_existing_credentials_file(deps: SimpleNamespace) -> None:
    deps.build_gluetun_secret_env.returns = {}
    deps.gluetun_env.write_text("WIREGUARD_PRIVATE_KEY=old\n")
    cli.execute_deployment(_result(StackStateFactory(with_vpn=True)), None, SYS_INFO, QUIET)
    assert deps.write_gluetun_env_file.calls == []


def test_disabling_vpn_removes_credentials_file(deps: SimpleNamespace) -> None:
    deps.gluetun_env.write_text("WIREGUARD_PRIVATE_KEY=old\n")
    deps.legacy_gluetun_env.parent.mkdir()
    deps.legacy_gluetun_env.write_text("WIREGUARD_PRIVATE_KEY=older\n")
    cli.execute_deployment(_result(), None, SYS_INFO, QUIET)
    assert not deps.gluetun_env.exists()
    assert not deps.legacy_gluetun_env.exists()


def test_snap_docker_unusable_media_folder_stops_before_changes(
    deps: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snap_docker, "snap_docker_path", lambda: "/snap/bin/docker")
    monkeypatch.setattr(cli, "STACK_DIR", Path("/home/alice/arr-stack"))
    state = StackStateFactory(storage=StorageConfig(mode="local", local_path="/srv/media"))
    with pytest.raises(RuntimeError, match="Media folder: /srv/media"):
        cli.execute_deployment(_result(state=state), None, SYS_INFO, QUIET)
    assert deps.log == []


def test_host_paths_include_local_incomplete_only_for_nas_local_ssd() -> None:
    local = StackStateFactory(storage=StorageConfig(mode="local", local_path="/home/a/media"))
    assert set(cli._host_paths(local)) == {"Stack directory", "Media folder"}
    nas = StackStateFactory(
        storage=StorageConfig(
            mode="nas",
            nas=NasConfigFactory(mount_point="/mnt/media"),
            sabnzbd_incomplete_mode="local_ssd",
            sabnzbd_local_incomplete_path="/home/a/incomplete",
        )
    )
    paths = cli._host_paths(nas)
    assert paths["Media folder"] == "/mnt/media"
    assert paths["SABnzbd incomplete folder"] == "/home/a/incomplete"


def test_dry_run_keeps_credentials_file(deps: SimpleNamespace) -> None:
    deps.gluetun_env.write_text("x")
    cli.execute_deployment(_result(), None, SYS_INFO, QUIET, dry_run=True)
    assert deps.gluetun_env.exists()


def test_purge_removed_app_configs(deps: SimpleNamespace) -> None:
    (deps.config_dir / "lidarr").mkdir(parents=True)
    (deps.config_dir / "lidarr" / "config.xml").write_text("x")
    diff = StateDiffFactory(removed_apps=["lidarr", "bazarr"])
    result = _result(diff=diff, purge_removed_configs=True)
    cli.execute_deployment(result, StackStateFactory(), SYS_INFO, QUIET)
    assert not (deps.config_dir / "lidarr").exists()


def test_removed_configs_kept_without_purge(deps: SimpleNamespace) -> None:
    (deps.config_dir / "lidarr").mkdir(parents=True)
    diff = StateDiffFactory(removed_apps=["lidarr"])
    cli.execute_deployment(_result(diff=diff), StackStateFactory(), SYS_INFO, QUIET)
    assert (deps.config_dir / "lidarr").exists()


def test_recyclarr_skipped_without_radarr_or_sonarr(deps: SimpleNamespace) -> None:
    state = StackStateFactory(apps=["recyclarr", "jellyfin"])
    cli.execute_deployment(_result(state), None, SYS_INFO, QUIET)
    assert "configure_recyclarr" not in deps.log


def test_no_admin_password_means_no_admin_creds(deps: SimpleNamespace) -> None:
    state = StackStateFactory(apps=["radarr"])
    secrets = RuntimeSecretsFactory(admin_password="")
    cli.execute_deployment(_result(state, secrets=secrets), None, SYS_INFO, QUIET)
    assert deps.configure_radarr.calls[0][1]["admin_creds"] is None


# ---------- _load_non_interactive


def _write_config(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    return path


def test_non_interactive_fills_host_defaults(tmp_path: Path) -> None:
    path = _write_config(tmp_path, {"apps": ["radarr"]})
    result = cli._load_non_interactive(path, None, SYS_INFO)
    s = result.state
    assert (s.puid, s.pgid, s.username) == (1001, 1002, "alice")
    assert (s.render_gid, s.video_gid) == (109, 44)
    assert result.diff.is_first_install
    assert result.migration_action == "copy_keep"
    assert result.purge_removed_configs is False
    assert result.secrets.admin_username == "admin"


def test_non_interactive_respects_explicit_values_and_secrets(tmp_path: Path) -> None:
    data = {
        "apps": ["radarr", "prowlarr"],
        "puid": 2000,
        "pgid": 2001,
        "username": "bob",
        "render_gid": None,
        "video_gid": None,
        "migration_action": "move",
        "purge_removed_configs": True,
        "secrets": {
            "admin_username": "boss",
            "admin_password": "pw",
            "usenet_port": "119",
            "usenet_ssl": False,
            "vpn_wireguard_endpoint_port": 51820,
            "indexers": [
                {"schema_name": "NZBgeek", "api_key": "k"},
                {"schema_name": "YTS", "display_name": "YTS.mx", "protocol": "torrent"},
            ],
        },
    }
    existing = StackStateFactory(apps=["radarr", "sonarr"])
    result = cli._load_non_interactive(_write_config(tmp_path, data), existing, SYS_INFO)
    s = result.state
    assert (s.puid, s.pgid, s.username, s.render_gid, s.video_gid) == (
        2000,
        2001,
        "bob",
        None,
        None,
    )
    assert s.admin_username == "boss"
    assert result.secrets.usenet_port == 119 and result.secrets.usenet_ssl is False
    assert result.secrets.vpn_wireguard_endpoint_port == "51820"
    assert [(i.display_name, i.protocol) for i in result.secrets.indexers] == [
        ("NZBgeek", "usenet"),
        ("YTS.mx", "torrent"),
    ]
    assert result.migration_action == "move" and result.purge_removed_configs
    assert result.diff.added_apps == ["prowlarr"] and result.diff.removed_apps == ["sonarr"]


@pytest.mark.parametrize(
    ("vpn", "expected"),
    [
        ({"enabled": True}, "192.168.7.0/24"),
        (
            {"enabled": True, "outbound_subnets": "192.168.0.0/16,10.0.0.0/8,172.16.0.0/12"},
            "192.168.7.0/24",
        ),
        ({"enabled": True, "outbound_subnets": "10.10.0.0/16"}, "10.10.0.0/16"),
        ({"enabled": False}, "192.168.0.0/16"),
    ],
)
def test_non_interactive_vpn_outbound_subnet(
    tmp_path: Path, vpn: dict[str, Any], expected: str
) -> None:
    result = cli._load_non_interactive(_write_config(tmp_path, {"vpn": vpn}), None, SYS_INFO)
    assert result.state.vpn.outbound_subnets == expected


@pytest.mark.parametrize(
    ("apps", "vpn", "expected"),
    [
        (["qbittorrent", "prowlarr"], {"enabled": True}, ["qbittorrent", "prowlarr"]),
        (["qbittorrent"], {"enabled": True}, ["qbittorrent"]),
        (
            ["qbittorrent", "prowlarr"],
            {"enabled": True, "routed_apps": ["qbittorrent"]},
            ["qbittorrent"],
        ),
    ],
)
def test_non_interactive_vpn_routes_prowlarr_by_default(
    tmp_path: Path, apps: list[str], vpn: dict[str, Any], expected: list[str]
) -> None:
    path = _write_config(tmp_path, {"apps": apps, "vpn": vpn})
    result = cli._load_non_interactive(path, None, SYS_INFO)
    assert result.state.vpn.routed_apps == expected


def test_non_interactive_stops_torrents_unless_told_not_to(tmp_path: Path) -> None:
    result = cli._load_non_interactive(_write_config(tmp_path, {}), None, SYS_INFO)
    assert result.stop_torrents_before_vpn_off is True
    path = _write_config(tmp_path, {"stop_torrents_before_vpn_off": False})
    assert cli._load_non_interactive(path, None, SYS_INFO).stop_torrents_before_vpn_off is False


# ---------- main


@pytest.fixture
def main_deps(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    log: list[str] = []
    rec = SimpleNamespace(log=log)
    for name, ret in [
        ("detect_system_info", SYS_INFO),
        ("ensure_snap_docker_can_see", None),
        ("migrate_legacy_gluetun_env_file", False),
        ("load_state", None),
        ("ensure_system_packages", None),
        ("run_wizard", "wizard-result"),
        ("_load_non_interactive", "file-result"),
        ("execute_deployment", 0),
    ]:
        r = Recorder(name, log, ret)
        setattr(rec, name, r)
        monkeypatch.setattr(cli, name, r)
    monkeypatch.setattr(cli, "Console", lambda: QUIET)
    monkeypatch.setattr(cli, "STACK_DIR", Path("/data/arr-stack"))
    # Kept out of `log` so the phase-order assertions stay about deployment steps.
    rec.read_stack_dir_pointer = Recorder("read_stack_dir_pointer", [], None)
    monkeypatch.setattr(cli, "read_stack_dir_pointer", rec.read_stack_dir_pointer)
    return rec


def test_main_interactive(main_deps: SimpleNamespace) -> None:
    assert cli.main(["--dry-run"]) == 0
    assert main_deps.log == [
        "detect_system_info",
        "ensure_snap_docker_can_see",
        "migrate_legacy_gluetun_env_file",
        "load_state",
        "ensure_system_packages",
        "run_wizard",
        "execute_deployment",
    ]
    args, kwargs = main_deps.execute_deployment.calls[0]
    assert args[0] == "wizard-result" and kwargs["dry_run"] is True


def test_main_non_interactive(main_deps: SimpleNamespace) -> None:
    main_deps.execute_deployment.returns = 1
    assert cli.main(["--config", "/tmp/c.json"]) == 1
    assert "run_wizard" not in main_deps.log
    assert main_deps._load_non_interactive.calls[0][0][0] == Path("/tmp/c.json")
    assert main_deps.execute_deployment.calls[0][1]["dry_run"] is False


@pytest.mark.parametrize(("exc", "code"), [(KeyboardInterrupt(), 130), (RuntimeError("boom"), 1)])
def test_main_error_handling(main_deps: SimpleNamespace, exc: BaseException, code: int) -> None:
    main_deps.execute_deployment.returns = exc
    assert cli.main([]) == code


def test_main_accepts_stack_dir_matching_loaded_dir(main_deps: SimpleNamespace) -> None:
    assert cli.main(["--stack-dir", "/data/arr-stack/", "--dry-run"]) == 0
    assert "execute_deployment" in main_deps.log


def test_main_rejects_stack_dir_not_applied_at_import(main_deps: SimpleNamespace) -> None:
    assert cli.main(["--stack-dir", "/elsewhere"]) == 2
    assert main_deps.log == []


def test_main_accepts_relative_stack_dir_from_cwd(
    main_deps: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir("/")
    assert cli.main(["--stack-dir", "data/arr-stack", "--dry-run"]) == 0
    assert "execute_deployment" in main_deps.log


def test_main_rejects_tilde_stack_dir(main_deps: SimpleNamespace) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--stack-dir", "~/arr-stack"])
    assert excinfo.value.code == 2


def test_main_warns_when_previous_install_lives_elsewhere(
    main_deps: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    main_deps.read_stack_dir_pointer.returns = tmp_path
    console = Console(record=True, width=200)
    monkeypatch.setattr(cli, "Console", lambda: console)
    assert cli.main([]) == 0
    assert f"existing stack is installed in {tmp_path}" in console.export_text()


def test_main_stops_on_snap_docker_before_wizard(main_deps: SimpleNamespace) -> None:
    main_deps.ensure_snap_docker_can_see.returns = RuntimeError("snap docker")
    assert cli.main([]) == 1
    assert "run_wizard" not in main_deps.log
    assert "execute_deployment" not in main_deps.log
