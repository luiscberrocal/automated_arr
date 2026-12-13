"""Interactive wizard tests driven by a scripted fake of `questionary`.

Every prompt is answered either from an explicit script (matched by a fragment of the
question text) or, when unscripted, with the prompt's own default. Scripted answers are
also run through the prompt's `validate` callable so invalid scripts fail loudly.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from arr_installer.models import IndexerSpec, RuntimeSecrets, StackState
from arr_installer.state import diff_states
from arr_installer.ui import wizard
from arr_installer.ui.wizard import WizardResult, run_wizard
from questionary import Separator
from rich.console import Console

from tests.factories import (
    NasConfigFactory,
    NasShareFactory,
    RuntimeSecretsFactory,
    StackStateFactory,
    SystemInfoFactory,
    VpnConfigFactory,
)

_UNSET = object()


@dataclass
class Prompt:
    kind: str
    message: str
    kwargs: dict[str, Any]


@dataclass
class Script:
    """Queue of answers keyed by a fragment of the question text."""

    entries: list[tuple[str, list[Any]]] = field(default_factory=list)
    asked: list[Prompt] = field(default_factory=list)

    def answer(self, fragment: str, *values: Any) -> Script:
        self.entries.append((fragment, list(values)))
        return self

    def was_asked(self, fragment: str) -> bool:
        return any(fragment in p.message for p in self.asked)

    def _scripted(self, message: str) -> Any:
        for fragment, queue in self.entries:
            if fragment in message and queue:
                return queue.pop(0)
        return _UNSET

    def respond(self, prompt: Prompt) -> Any:
        self.asked.append(prompt)
        value = self._scripted(prompt.message)
        if value is _UNSET:
            return self._default(prompt)
        validate = prompt.kwargs.get("validate")
        if validate is not None and isinstance(value, str):
            assert validate(value) is True, f"scripted answer {value!r} fails validation"
        return value

    @staticmethod
    def _default(prompt: Prompt) -> Any:
        kw = prompt.kwargs
        choices = [c for c in kw.get("choices", []) if not isinstance(c, Separator)]
        if prompt.kind == "select":
            return kw["default"] if kw.get("default") is not None else choices[0].value
        if prompt.kind == "checkbox":
            return [c.value for c in choices if c.checked]
        if prompt.kind == "confirm":
            return kw.get("default", True)
        if prompt.kind == "text":
            return kw.get("default", "")
        raise AssertionError(f"Unscripted {prompt.kind} prompt: {prompt.message!r}")

    def remaining(self) -> list[tuple[str, list[Any]]]:
        return [(f, q) for f, q in self.entries if q]


class _FakeQuestion:
    def __init__(self, script: Script, prompt: Prompt) -> None:
        self.script = script
        self.prompt = prompt

    def ask(self) -> Any:
        return self.script.respond(self.prompt)


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> Iterator[Script]:
    s = Script()
    for kind in ("select", "checkbox", "confirm", "text", "password"):

        def factory(message: str, _kind: str = kind, **kwargs: Any) -> _FakeQuestion:
            return _FakeQuestion(s, Prompt(_kind, message, kwargs))

        monkeypatch.setattr(wizard.questionary, kind, factory)
    yield s
    assert s.remaining() == [], f"scripted answers never asked for: {s.remaining()}"


@pytest.fixture
def nas_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    env: dict[str, Any] = {
        "reachable": [True],
        "nfs": ([NasShareFactory(host="nas", description="Allowed: *")], None),
        "smb_guest": ([], "NT_STATUS_ACCESS_DENIED"),
        "smb_auth": ([NasShareFactory(smb=True, host="nas")], None),
        "smb_calls": [],
    }

    def reachable(host: str) -> bool:
        queue = env["reachable"]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def smb(host: str, **kwargs: Any) -> Any:
        env["smb_calls"].append(kwargs)
        return env["smb_guest"] if kwargs.get("guest", True) else env["smb_auth"]

    monkeypatch.setattr(wizard, "check_nas_reachable", reachable)
    monkeypatch.setattr(wizard, "discover_nfs_shares", lambda host: env["nfs"])
    monkeypatch.setattr(wizard, "discover_smb_shares", smb)
    return env


@pytest.fixture
def gluetun_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / ".gluetun.env"
    monkeypatch.setattr(wizard, "GLUETUN_ENV_FILE", path)
    return path


def _console() -> Console:
    return Console(record=True, width=200)


def _with_password(s: Script, pw: str = "hunter22") -> Script:
    return s.answer("admin password (used", pw).answer("Confirm Web UI admin password", pw)


# ---------- full runs


def test_fresh_install_with_defaults(script: Script, tmp_path: Path) -> None:
    _with_password(script).answer("local folder path", str(tmp_path / "media"))
    sys_info = SystemInfoFactory()
    console = _console()
    result = run_wizard(sys_info, None, console)

    s = result.state
    assert s.apps == ["radarr", "sonarr", "prowlarr", "sabnzbd", "jellyfin", "recyclarr"]
    assert not s.vpn.enabled
    assert s.storage.mode == "local" and s.storage.local_path == str(tmp_path / "media")
    assert (s.puid, s.pgid, s.username) == (1001, 1001, "alice")
    assert s.timezone == "America/Panama"
    assert s.recyclarr_preset == "hd_1080p"
    assert s.jellyfin_hw_transcoding is False
    assert s.docker_gid == 998
    assert result.secrets.admin_password == "hunter22"
    assert result.diff.is_first_install
    assert result.migration_action == "skip" and not result.purge_removed_configs
    assert not script.was_asked("GPU detected")

    out = console.export_text()
    assert "Deployment Plan Summary" in out
    assert "Disabled (Standard mode)" in out
    assert "admin / ••••••••" in out


def test_fresh_install_with_gpu_usenet_and_indexers(script: Script, tmp_path: Path) -> None:
    _with_password(script)
    script.answer("Select the programs", ["radarr", "sabnzbd", "prowlarr", "jellyfin"])
    script.answer("Timezone", "  ")
    script.answer("GPU detected", True)
    script.answer("Usenet provider server", True)
    script.answer("Usenet server host", "news.example.com")
    script.answer("Usenet server port", "abc")
    script.answer("Use SSL/TLS", False)
    script.answer("Usenet username", " bob ")
    script.answer("Usenet password", "pw")
    script.answer("Max connections", "50")
    script.answer("Configure Usenet / Torrent indexers", True)
    script.answer(
        "Select indexers",
        [
            ("NZBgeek", "NZBgeek", "usenet", True),
            ("YTS", "YTS", "torrent", False),
            ("Generic Torznab", "Custom Torznab", "torrent", True),
        ],
    )
    script.answer("Enter your NZBgeek API key", " geek ")
    script.answer("Display name for Custom Torznab", "MyTracker")
    script.answer("Base URL for MyTracker", "https://tracker.example")
    script.answer("API key for MyTracker", "trk")

    console = _console()
    result = run_wizard(SystemInfoFactory(with_gpu=True), None, console)
    s, sec = result.state, result.secrets
    assert s.timezone == "Etc/UTC"
    assert s.jellyfin_hw_transcoding is True and s.render_gid == 109
    assert (sec.usenet_host, sec.usenet_port, sec.usenet_ssl) == ("news.example.com", 563, False)
    assert (sec.usenet_username, sec.usenet_connections) == ("bob", 50)
    assert sec.indexers == [
        IndexerSpec(
            schema_name="NZBgeek", display_name="NZBgeek", protocol="usenet", api_key="geek"
        ),
        IndexerSpec(schema_name="YTS", display_name="YTS", protocol="torrent"),
        IndexerSpec(
            schema_name="Generic Torznab",
            display_name="MyTracker",
            protocol="torrent",
            api_key="trk",
            base_url="https://tracker.example",
        ),
    ]
    out = console.export_text()
    assert "news.example.com:563 (plain, 50 connections)" in out
    assert "MyTracker (torrent)" in out
    assert "Enabled (/dev/dri)" in out


def test_password_mismatch_reprompts(script: Script, capsys: pytest.CaptureFixture[str]) -> None:
    script.answer("Select the programs", ["radarr"])
    script.answer("admin password (used", "first1", "second2")
    script.answer("Confirm Web UI admin password", "nope!!", "second2")
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.secrets.admin_password == "second2"
    assert "Passwords did not match" in capsys.readouterr().out


def test_empty_app_selection_reprompts(script: Script, capsys: pytest.CaptureFixture[str]) -> None:
    script.answer("Select the programs", [], ["seerr"])
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.state.apps == ["seerr"]
    assert not script.was_asked("admin password"), "no auth apps selected"
    assert "Please select at least one program" in capsys.readouterr().out


def test_declining_confirmation_aborts(script: Script) -> None:
    script.answer("Select the programs", ["seerr"])
    script.answer("Proceed with installation", False)
    with pytest.raises(KeyboardInterrupt, match="Aborted"):
        run_wizard(SystemInfoFactory(), None, _console())


def test_ctrl_c_on_any_prompt_cancels(script: Script) -> None:
    script.answer("Choose your installation mode", None)
    with pytest.raises(KeyboardInterrupt, match="cancelled"):
        run_wizard(SystemInfoFactory(), None, _console())


# ---------- re-runs


def test_rerun_preselects_existing_and_keeps_passwords(script: Script) -> None:
    existing = StackStateFactory(
        apps=["radarr", "sonarr", "recyclarr"],
        recyclarr_preset="uhd_4k",
        timezone="Europe/Madrid",
        puid=2000,
        admin_username="boss",
    )
    script.answer("Set or update the unified Web UI", False)
    result = run_wizard(SystemInfoFactory(), existing, _console())
    assert result.state.apps == ["radarr", "sonarr", "recyclarr"]
    assert result.state.recyclarr_preset == "uhd_4k"
    assert result.state.timezone == "Europe/Madrid"
    assert result.state.puid == 2000
    assert result.state.admin_username == "boss"
    assert result.secrets.admin_password == ""
    assert not result.diff.has_any_changes
    prompt = next(p for p in script.asked if "Set or update" in p.message)
    assert "No keeps your existing passwords" in prompt.message


def test_rerun_adding_auth_app_recommends_new_credentials(script: Script) -> None:
    existing = StackStateFactory(apps=["radarr"])
    script.answer("Select the programs", ["radarr", "sonarr"])
    _with_password(script)
    run_wizard(SystemInfoFactory(), existing, _console())
    prompt = next(p for p in script.asked if "Set or update" in p.message)
    assert "newly added sonarr" in prompt.message
    assert prompt.kwargs["default"] is True


def test_rerun_removing_apps_and_migrating_storage(script: Script, tmp_path: Path) -> None:
    old_root = tmp_path / "old"
    (old_root / "media" / "movies").mkdir(parents=True)
    (old_root / "media" / "movies" / "film.mkv").write_text("x")
    existing = StackStateFactory(
        apps=["radarr", "sonarr", "sabnzbd"], storage__local_path=str(old_root)
    )
    script.answer("Select the programs", ["radarr", "sabnzbd"])
    script.answer("Set or update the unified Web UI", False)
    script.answer("local folder path", str(tmp_path / "new"))
    script.answer("How should we migrate them", "move")
    script.answer("Also delete config folders for removed apps (sonarr)", True)
    console = _console()
    result = run_wizard(SystemInfoFactory(), existing, console)
    assert result.migration_action == "move"
    assert result.purge_removed_configs is True
    out = console.export_text()
    assert "Apps to Remove" in out and "sonarr" in out
    assert "(action: move)" in out
    assert "preserving existing passwords" in out


def test_storage_change_without_old_data_skips_migration(script: Script, tmp_path: Path) -> None:
    existing = StackStateFactory(apps=["seerr"], storage__local_path=str(tmp_path / "empty"))
    script.answer("local folder path", str(tmp_path / "new"))
    result = run_wizard(SystemInfoFactory(), existing, _console())
    assert result.diff.storage_changed
    assert result.migration_action == "skip"
    assert not script.was_asked("How should we migrate")


# ---------- NAS storage


def test_nas_nfs_share_with_local_ssd_incomplete(
    script: Script, nas_env: dict[str, Any], tmp_path: Path
) -> None:
    nfs_share = nas_env["nfs"][0][0]
    _with_password(script)
    script.answer("Select the programs", ["radarr", "sabnzbd"])
    script.answer("Where do you want to store", "nas")
    script.answer("NAS IP address", "nas")
    script.answer("Probe SMB shares", False)
    script.answer("Select the shared folder on nas", nfs_share)
    script.answer("Local mount point", "/mnt/nas")
    script.answer("Optional subfolder", "/arr/")
    script.answer("store its 'incomplete' downloads", "local_ssd")
    script.answer("Local SSD folder", "/opt/incomplete")
    console = _console()
    result = run_wizard(SystemInfoFactory(), None, console)

    storage = result.state.storage
    assert storage.mode == "nas"
    assert storage.nas is not None
    assert (storage.nas.protocol, storage.nas.host, storage.nas.share_path) == (
        "nfs",
        "nas",
        "/export/media",
    )
    assert storage.nas.subfolder == "arr" and storage.nas.smb_username == ""
    assert storage.media_root == "/mnt/nas/arr"
    prompt = next(p for p in script.asked if "Optional subfolder" in p.message)
    assert prompt.kwargs["validate"]("arr") is True
    assert "inside the share" in prompt.kwargs["validate"]("../etc")
    assert storage.sabnzbd_incomplete_mode == "local_ssd"
    assert storage.sabnzbd_local_incomplete_path == "/opt/incomplete"
    out = console.export_text()
    assert "NFS://nas:/export/media → /mnt/nas/arr" in out
    assert "Mini PC SSD (/opt/incomplete → /incomplete)" in out


def test_nas_smb_with_credential_probe(script: Script, nas_env: dict[str, Any]) -> None:
    nas_env["nfs"] = ([], "showmount not installed")
    smb_share = nas_env["smb_auth"][0][0]
    script.answer("Select the programs", ["seerr"])
    script.answer("Where do you want to store", "nas")
    script.answer("NAS IP address", "nas")
    script.answer("Probe SMB shares", True)
    script.answer("SMB username", "bob")
    script.answer("SMB password", "pw")
    script.answer("Select the shared folder", smb_share)
    console = _console()
    result = run_wizard(SystemInfoFactory(), None, console)

    nas = result.state.storage.nas
    assert nas is not None
    assert (nas.protocol, nas.smb_username, nas.smb_guest) == ("smb", "bob", False)
    assert result.secrets.smb_password == "pw"
    assert nas_env["smb_calls"][-1] == {"username": "bob", "password": "pw", "guest": False}
    assert not script.was_asked("Does mounting this SMB share require")
    assert "SMB://nas/media" in console.export_text()


def test_nas_smb_probe_failure_then_manual_entry(script: Script, nas_env: dict[str, Any]) -> None:
    nas_env["nfs"] = ([], None)
    nas_env["smb_auth"] = ([], "NT_STATUS_LOGON_FAILURE")
    script.answer("Select the programs", ["seerr"])
    script.answer("Where do you want to store", "nas")
    script.answer("NAS IP address", "nas")
    script.answer("Probe SMB shares", True)
    script.answer("SMB username", "bob")
    script.answer("SMB password", "bad")
    script.answer("Select the shared folder", "MANUAL")
    script.answer("Protocol:", "smb")
    script.answer("Share path", "media")
    result = run_wizard(SystemInfoFactory(), None, _console())
    nas = result.state.storage.nas
    assert nas is not None
    # smb_guest was already False from the probe, so no second credential prompt.
    assert (nas.share_path, nas.smb_username) == ("media", "bob")
    assert result.secrets.smb_password == "bad"


def test_nas_guest_smb_share_requiring_credentials(script: Script, nas_env: dict[str, Any]) -> None:
    guest_share = NasShareFactory(smb=True, host="nas", share_path="public")
    nas_env["smb_guest"] = ([guest_share], None)
    script.answer("Select the programs", ["seerr"])
    script.answer("Where do you want to store", "nas")
    script.answer("NAS IP address", "nas")
    script.answer("Select the shared folder", guest_share)
    script.answer("Does mounting this SMB share require", True)
    script.answer("SMB username", "dave")
    script.answer("SMB password", "pw")
    result = run_wizard(SystemInfoFactory(), None, _console())
    nas = result.state.storage.nas
    assert nas is not None
    assert (nas.share_path, nas.smb_username, nas.smb_guest) == ("public", "dave", False)


def test_nas_guest_smb_share_without_credentials(script: Script, nas_env: dict[str, Any]) -> None:
    guest_share = NasShareFactory(smb=True, host="nas", share_path="public")
    nas_env["smb_guest"] = ([guest_share], None)
    script.answer("Select the programs", ["seerr"])
    script.answer("Where do you want to store", "nas")
    script.answer("NAS IP address", "nas")
    script.answer("Select the shared folder", guest_share)
    script.answer("Does mounting this SMB share require", False)
    result = run_wizard(SystemInfoFactory(), None, _console())
    nas = result.state.storage.nas
    assert nas is not None and nas.smb_guest is True and nas.smb_username == ""


def test_nas_unreachable_retry_and_rescan(script: Script, nas_env: dict[str, Any]) -> None:
    nas_env["reachable"] = [False, False, True]
    nfs_share = nas_env["nfs"][0][0]
    script.answer("Select the programs", ["seerr"])
    script.answer("Where do you want to store", "nas")
    script.answer("NAS IP address", "bad-ip", "slow-nas", "nas")
    script.answer("Try a different IP", True, False)
    script.answer("Probe SMB shares", False, False)
    script.answer("Select the shared folder", "RESCAN", nfs_share)
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.state.storage.nas is not None
    assert result.state.storage.nas.host == "nas"


def test_nas_rerun_uses_existing_defaults(script: Script, nas_env: dict[str, Any]) -> None:
    existing = StackStateFactory(
        apps=["seerr"],
        on_nas=True,
        storage__nas__host="nas",
        storage__nas__mount_point="/mnt/old",
        storage__nas__subfolder="arr",
    )
    nfs_share = nas_env["nfs"][0][0]
    script.answer("Probe SMB shares", False)
    script.answer("Select the shared folder", nfs_share)
    result = run_wizard(SystemInfoFactory(), existing, _console())
    nas = result.state.storage.nas
    assert nas is not None
    assert (nas.host, nas.mount_point, nas.subfolder) == ("nas", "/mnt/old", "arr")


# ---------- VPN


def _vpn_script(script: Script, *apps: str) -> Script:
    script.answer("Choose your installation mode", "vpn")
    if apps:
        script.answer("Select the programs", list(apps))
    return script


def test_vpn_mode_preselects_qbittorrent(script: Script) -> None:
    _vpn_script(script)
    _with_password(script)
    script.answer("WireGuard Private Key", " wgkey ")
    console = _console()
    result = run_wizard(SystemInfoFactory(), None, console)
    vpn = result.state.vpn
    assert "qbittorrent" in result.state.apps
    assert vpn.enabled and vpn.provider == "protonvpn" and vpn.vpn_type == "wireguard"
    assert vpn.port_forwarding is True and vpn.free_only is False
    # Prowlarr is routed by default so tracker sites never see the home IP
    assert vpn.routed_apps == ["qbittorrent", "prowlarr"]
    assert result.secrets.vpn_wireguard_private_key == "wgkey"
    out = console.export_text()
    assert "protonvpn (WIREGUARD, location=Auto, Port Forwarding=ON)" in out


def test_vpn_fresh_install_uses_detected_lan_subnet(script: Script) -> None:
    _vpn_script(script, "qbittorrent")
    _with_password(script)
    script.answer("WireGuard Private Key", "k")
    result = run_wizard(SystemInfoFactory(primary_ip="10.0.5.7"), None, _console())
    assert result.state.vpn.outbound_subnets == "10.0.5.0/24"


def test_vpn_enabled_on_rerun_uses_detected_lan_subnet(script: Script) -> None:
    existing = StackStateFactory(apps=["qbittorrent"], vpn=VpnConfigFactory(enabled=False))
    script.answer("Choose your installation mode", "vpn")
    script.answer("Set or update the unified Web UI", False)
    script.answer("WireGuard Private Key", "k")
    result = run_wizard(SystemInfoFactory(primary_ip="10.0.5.7"), existing, _console())
    assert result.state.vpn.enabled
    assert result.state.vpn.outbound_subnets == "10.0.5.0/24"


def test_vpn_protonvpn_free_tier_openvpn_routes_both(script: Script) -> None:
    _vpn_script(script, "qbittorrent", "prowlarr")
    _with_password(script)
    script.answer("Which apps should route", "both")
    script.answer("Select VPN protocol", "openvpn")
    script.answer("Which ProtonVPN plan", "free")
    script.answer("OpenVPN service username", "user")
    script.answer("OpenVPN service password", "pass")
    script.answer("VPN Server Country", " Netherlands ")
    console = _console()
    result = run_wizard(SystemInfoFactory(), None, console)
    vpn = result.state.vpn
    assert vpn.routed_apps == ["qbittorrent", "prowlarr"]
    assert vpn.free_only and not vpn.port_forwarding
    assert vpn.server_countries == "Netherlands"
    assert not script.was_asked("Port Forwarding")
    assert (result.secrets.vpn_openvpn_user, result.secrets.vpn_openvpn_password) == (
        "user",
        "pass",
    )
    assert "location=Netherlands, Free tier" in console.export_text()


def test_vpn_without_routable_apps(script: Script) -> None:
    _vpn_script(script, "seerr")
    script.answer("WireGuard Private Key", "k")
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.state.vpn.routed_apps == []


def test_vpn_nordvpn_token_exchange(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[str] = []

    def fetch(token: str) -> str:
        attempts.append(token)
        if token == "bad":
            raise ValueError("401 Unauthorized")
        return "nordkey"

    monkeypatch.setattr(wizard, "fetch_nordvpn_wireguard_key", fetch)
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "nordvpn")
    script.answer("Select VPN protocol", "wireguard")
    script.answer("NordVPN WireGuard private key", "token")
    script.answer("NordVPN Access Token", "bad", " good ")
    script.answer("Try again?", True)
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert attempts == ["bad", "good"]
    assert result.secrets.vpn_wireguard_private_key == "nordkey"
    assert result.state.vpn.provider == "nordvpn"


def test_vpn_nordvpn_token_failure_falls_back_to_manual(
    script: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(token: str) -> str:
        raise RuntimeError("API down")

    monkeypatch.setattr(wizard, "fetch_nordvpn_wireguard_key", fail)
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "nordvpn")
    script.answer("Select VPN protocol", "wireguard")
    script.answer("NordVPN WireGuard private key", "token")
    script.answer("NordVPN Access Token", "tok")
    script.answer("Try again?", False)
    script.answer("WireGuard Private Key", "manualkey")
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.secrets.vpn_wireguard_private_key == "manualkey"


def test_vpn_nordvpn_manual_key(script: Script) -> None:
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "nordvpn")
    script.answer("Select VPN protocol", "wireguard")
    script.answer("NordVPN WireGuard private key", "manual")
    script.answer("WireGuard Private Key", "k")
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.secrets.vpn_wireguard_private_key == "k"


def test_vpn_mullvad_manual_addresses(script: Script) -> None:
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "mullvad")
    script.answer("WireGuard Private Key", "k")
    script.answer("WireGuard Address CIDR", "10.64.0.2/32")
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.secrets.vpn_wireguard_addresses == "10.64.0.2/32"
    assert not script.was_asked("Select VPN protocol"), "Mullvad is WireGuard-only"


def test_vpn_surfshark_conf_file_import(script: Script, tmp_path: Path) -> None:
    conf = tmp_path / "wg.conf"
    conf.write_text("[Interface]\nPrivateKey = filekey\nAddress = 10.14.0.2/16\n")
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "surfshark")
    script.answer("How would you like to enter WireGuard settings", "file")
    script.answer("Path to WireGuard .conf file", str(conf))
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.secrets.vpn_wireguard_private_key == "filekey"
    assert result.secrets.vpn_wireguard_addresses == "10.14.0.2/16"


def test_vpn_custom_wireguard_conf_import(script: Script, tmp_path: Path) -> None:
    conf = tmp_path / "custom.conf"
    conf.write_text(
        "[Interface]\nPrivateKey = pk\nAddress = 10.0.0.2/32\n"
        "[Peer]\nPublicKey = pub\nPresharedKey = psk\nEndpoint = 198.51.100.1:51820\n"
    )
    _vpn_script(script, "qbittorrent")
    _with_password(script)
    script.answer("Select your VPN provider", "custom_wg")
    script.answer("Path to WireGuard .conf file", str(conf))
    script.answer("Optional static forwarded port", " 51413 ")
    console = _console()
    result = run_wizard(SystemInfoFactory(), None, console)
    sec, vpn = result.secrets, result.state.vpn
    assert (vpn.provider, vpn.vpn_type) == ("custom", "wireguard")
    assert vpn.firewall_vpn_input_ports == "51413"
    assert (sec.vpn_wireguard_public_key, sec.vpn_wireguard_endpoint_ip) == ("pub", "198.51.100.1")
    assert sec.vpn_wireguard_endpoint_port == "51820"
    assert sec.vpn_wireguard_preshared_key == "psk"
    assert not script.was_asked("VPN Server Country"), "custom configs skip location"


def test_vpn_custom_wireguard_manual_fields(script: Script) -> None:
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "custom_wg")
    script.answer("How would you like to enter WireGuard settings", "manual")
    script.answer("WireGuard Private Key", "pk")
    script.answer("WireGuard Address CIDR", "10.0.0.2/32")
    script.answer("WireGuard Server Public Key", "pub")
    script.answer("WireGuard Server Endpoint IP", "198.51.100.1")
    script.answer("Optional WireGuard Preshared Key", " psk ")
    result = run_wizard(SystemInfoFactory(), None, _console())
    sec = result.secrets
    assert sec.vpn_wireguard_endpoint_port == "51820"
    assert sec.vpn_wireguard_preshared_key == "psk"


def test_vpn_airvpn_conf_without_preshared_key(script: Script, tmp_path: Path) -> None:
    conf = tmp_path / "air.conf"
    conf.write_text("PrivateKey = pk\nAddress = 10.1.0.2/32\n")
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "airvpn")
    script.answer("Select VPN protocol", "wireguard")
    script.answer("How would you like to enter WireGuard settings", "file")
    script.answer("Path to WireGuard .conf file", str(conf))
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.secrets.vpn_wireguard_preshared_key == ""
    assert not script.was_asked("Preshared Key"), "parsed .conf suppresses the PSK prompt"


def test_vpn_pia_uses_regions(script: Script) -> None:
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "private internet access")
    script.answer("Enable Gluetun native VPN Port Forwarding", False)
    script.answer("OpenVPN service username", "p1234567")
    script.answer("OpenVPN service password", "pw")
    script.answer("VPN Server Region", "CA Toronto")
    console = _console()
    result = run_wizard(SystemInfoFactory(), None, console)
    vpn = result.state.vpn
    assert (vpn.vpn_type, vpn.server_regions, vpn.server_countries) == ("openvpn", "CA Toronto", "")
    assert "location=CA Toronto" in console.export_text()


def test_vpn_custom_openvpn_with_credentials(script: Script, tmp_path: Path) -> None:
    ovpn = tmp_path / "my.ovpn"
    ovpn.write_text("remote 1.2.3.4 1194\n")
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "custom_ovpn")
    script.answer("Path to your custom .ovpn", str(ovpn))
    script.answer("OpenVPN username (leave empty", "u")
    script.answer("OpenVPN password", "p")
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.state.vpn.custom_openvpn_config_path == str(ovpn)
    assert result.secrets.vpn_custom_openvpn_src == str(ovpn)
    assert (result.secrets.vpn_openvpn_user, result.secrets.vpn_openvpn_password) == ("u", "p")


def test_vpn_custom_openvpn_embedded_credentials(script: Script, tmp_path: Path) -> None:
    ovpn = tmp_path / "my.ovpn"
    ovpn.write_text("remote 1.2.3.4 1194\n")
    _vpn_script(script, "seerr")
    script.answer("Select your VPN provider", "custom_ovpn")
    script.answer("Path to your custom .ovpn", str(ovpn))
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.secrets.vpn_openvpn_user == ""
    assert not script.was_asked("OpenVPN password")


def test_vpn_rerun_reuses_saved_credentials(script: Script, gluetun_env: Path) -> None:
    gluetun_env.write_text("WIREGUARD_PRIVATE_KEY=old\n")
    existing = StackStateFactory(
        apps=["qbittorrent", "prowlarr"],
        vpn=VpnConfigFactory(
            wireguard=True,
            routed_apps=["qbittorrent", "prowlarr"],
            port_forwarding=False,
            server_countries="Switzerland",
            outbound_subnets="192.168.0.0/16,10.0.0.0/8,172.16.0.0/12",
        ),
    )
    script.answer("Set or update the unified Web UI", False)
    result = run_wizard(SystemInfoFactory(), existing, _console())
    vpn = result.state.vpn
    assert script.was_asked("Keep existing saved VPN credentials")
    assert not script.was_asked("WireGuard Private Key")
    assert vpn.routed_apps == ["qbittorrent", "prowlarr"]
    assert vpn.port_forwarding is False, "re-run keeps previous port forwarding choice"
    assert vpn.server_countries == "Switzerland"
    assert vpn.outbound_subnets == "192.168.7.0/24", "legacy broad subnet list is replaced"
    assert result.secrets.has_vpn_secrets is False


def test_vpn_rerun_with_custom_provider_and_unknown_provider(
    script: Script, gluetun_env: Path
) -> None:
    existing = StackStateFactory(
        apps=["seerr"],
        vpn=VpnConfigFactory(openvpn=True, provider="custom", outbound_subnets="10.9.0.0/16"),
    )
    script.answer("Path to your custom .ovpn", __file__)
    result = run_wizard(SystemInfoFactory(), existing, _console())
    assert result.state.vpn.provider == "custom"
    assert result.state.vpn.vpn_type == "openvpn"
    assert result.state.vpn.outbound_subnets == "10.9.0.0/16"
    select = next(p for p in script.asked if "Select your VPN provider" in p.message)
    assert select.kwargs["default"] == "custom_ovpn"

    existing.vpn.provider = "some-retired-provider"
    existing.vpn.vpn_type = "wireguard"
    script.answer("WireGuard Private Key", "k")
    run_wizard(SystemInfoFactory(), existing, _console())
    select = [p for p in script.asked if "Select your VPN provider" in p.message][-1]
    assert select.kwargs["default"] == "protonvpn"


# ---------- summary rendering


def _summary(result: WizardResult, **sys_kwargs: Any) -> str:
    console = _console()
    wizard._render_summary(result, SystemInfoFactory(**sys_kwargs), console)
    return console.export_text()


def test_summary_shows_added_apps_on_rerun() -> None:
    existing = StackStateFactory(apps=["radarr"])
    state = StackStateFactory(apps=["radarr", "lidarr"])
    out = _summary(
        WizardResult(state=state, secrets=RuntimeSecrets(), diff=diff_states(existing, state))
    )
    assert "Apps to Add" in out and "lidarr" in out


def test_summary_nas_smb_and_vpn_routing_none() -> None:
    state = StackState(
        apps=["seerr"],
        storage=StackStateFactory(on_nas=True).storage,
        vpn=VpnConfigFactory(wireguard=True, routed_apps=["qbittorrent"]),
    )
    state.storage.nas = NasConfigFactory(smb_guest_share=True)
    out = _summary(
        WizardResult(state=state, secrets=RuntimeSecretsFactory(), diff=diff_states(None, state))
    )
    assert "SMB://192.168.1.50/media" in out
    assert "routing: None" in out


def test_summary_jellyfin_hw_disabled_without_gpu() -> None:
    state = StackStateFactory(apps=["jellyfin"], jellyfin_hw_transcoding=True)
    out = _summary(
        WizardResult(state=state, secrets=RuntimeSecrets(), diff=diff_states(None, state))
    )
    assert "Jellyfin HW Transcoding" in out and "Disabled" in out


# ---------- VPN routing default and leaving the VPN


def test_vpn_rerun_keeps_deliberate_qbittorrent_only_routing(
    script: Script, gluetun_env: Path
) -> None:
    gluetun_env.write_text("WIREGUARD_PRIVATE_KEY=old\n")
    existing = StackStateFactory(
        apps=["qbittorrent", "prowlarr"],
        vpn=VpnConfigFactory(wireguard=True, routed_apps=["qbittorrent"]),
    )
    script.answer("Set or update the unified Web UI", False)
    result = run_wizard(SystemInfoFactory(), existing, _console())
    select = next(p for p in script.asked if "Which apps should route" in p.message)
    assert select.kwargs["default"] == "qbittorrent"
    assert result.state.vpn.routed_apps == ["qbittorrent"]
    assert result.diff.apps_leaving_vpn == []


def test_vpn_enabled_on_rerun_routes_prowlarr_by_default(script: Script) -> None:
    existing = StackStateFactory(
        apps=["qbittorrent", "prowlarr"], vpn=VpnConfigFactory(enabled=False)
    )
    script.answer("Choose your installation mode", "vpn")
    script.answer("Set or update the unified Web UI", False)
    script.answer("WireGuard Private Key", "k")
    result = run_wizard(SystemInfoFactory(), existing, _console())
    assert result.state.vpn.routed_apps == ["qbittorrent", "prowlarr"]


def _vpn_install(*routed: str) -> StackState:
    return StackStateFactory(
        apps=["qbittorrent", "prowlarr"],
        vpn=VpnConfigFactory(wireguard=True, routed_apps=list(routed)),
    )


def test_turning_vpn_off_stops_torrents_by_default(script: Script) -> None:
    existing = _vpn_install("qbittorrent", "prowlarr")
    script.answer("Choose your installation mode", "standard")
    script.answer("Set or update the unified Web UI", False)
    script.answer("Current qBittorrent Web UI password", "oldpw")
    console = _console()
    result = run_wizard(SystemInfoFactory(), existing, console)
    assert result.diff.apps_leaving_vpn == ["qbittorrent", "prowlarr"]
    assert result.stop_torrents_before_vpn_off is True
    assert result.secrets.qbittorrent_current_password == "oldpw"
    out = console.export_text()
    assert "These apps will stop using the VPN" in out
    assert "Stopped before the switch" in out


def test_turning_vpn_off_can_keep_torrents_running_for_testing(script: Script) -> None:
    existing = _vpn_install("qbittorrent")
    script.answer("Choose your installation mode", "standard")
    script.answer("Set or update the unified Web UI", False)
    script.answer("What should happen to your torrents", "keep")
    console = _console()
    result = run_wizard(SystemInfoFactory(), existing, console)
    assert result.state.vpn.enabled is False
    assert result.stop_torrents_before_vpn_off is False
    assert not script.was_asked("Current qBittorrent Web UI password")
    assert "Kept running (will resume on your home IP)" in console.export_text()


def test_turning_vpn_off_can_be_cancelled(script: Script) -> None:
    existing = _vpn_install("qbittorrent")
    script.answer("Choose your installation mode", "standard")
    script.answer("Set or update the unified Web UI", False)
    script.answer("What should happen to your torrents", "cancel")
    with pytest.raises(KeyboardInterrupt):
        run_wizard(SystemInfoFactory(), existing, _console())


def test_only_prowlarr_leaving_vpn_asks_to_continue(script: Script, gluetun_env: Path) -> None:
    gluetun_env.write_text("WIREGUARD_PRIVATE_KEY=old\n")
    existing = _vpn_install("qbittorrent", "prowlarr")
    script.answer("Set or update the unified Web UI", False)
    script.answer("Which apps should route", "qbittorrent")
    result = run_wizard(SystemInfoFactory(), existing, _console())
    assert result.diff.apps_leaving_vpn == ["prowlarr"]
    assert script.was_asked("Continue without the VPN?")
    assert not script.was_asked("What should happen to your torrents")
    assert result.stop_torrents_before_vpn_off is False


def test_fresh_standard_install_has_no_vpn_warning(script: Script, tmp_path: Path) -> None:
    script.answer("Choose your installation mode", "standard")
    script.answer("Select the programs", ["qbittorrent"])
    _with_password(script).answer("local folder path", str(tmp_path / "media"))
    result = run_wizard(SystemInfoFactory(), None, _console())
    assert result.state.vpn.enabled is False
    assert not script.was_asked("What should happen to your torrents")
