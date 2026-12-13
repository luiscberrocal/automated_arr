"""Model behaviour tests (factory_boy) and property-based tests (Hypothesis)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest
from arr_installer.docker.registry import APP_REGISTRY
from arr_installer.models import NasConfig, StackState, StorageConfig, VpnConfig
from arr_installer.parsing import has_parent_segment
from arr_installer.state import diff_states, load_state, save_state
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from tests.factories import (
    NasConfigFactory,
    NasShareFactory,
    RuntimeSecretsFactory,
    StackStateFactory,
    StateDiffFactory,
    StorageConfigFactory,
    VpnConfigFactory,
)

# ---------- strategies

_text = st.text(alphabet=st.characters(codec="utf-8", exclude_categories=("Cs",)), max_size=20)
_path_segment = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=8)
_abs_path = st.lists(_path_segment, min_size=1, max_size=4).map(lambda p: "/" + "/".join(p))
_app_ids = sorted(a for a in APP_REGISTRY if a != "jellyseerr")
# NasConfig rejects subfolders that climb out of the mount point
_subfolder = _text.filter(lambda s: not has_parent_segment(s))

nas_configs = st.builds(
    NasConfig,
    protocol=st.sampled_from(["nfs", "smb"]),
    host=_text,
    share_path=_text,
    mount_point=_abs_path,
    subfolder=_subfolder,
    smb_username=_text,
    smb_guest=st.booleans(),
)

storage_configs = st.builds(
    StorageConfig,
    mode=st.sampled_from(["local", "nas"]),
    local_path=_abs_path,
    nas=st.none() | nas_configs,
    sabnzbd_incomplete_mode=st.sampled_from(["media_root", "local_ssd"]),
    sabnzbd_local_incomplete_path=_abs_path,
)

vpn_configs = st.builds(
    VpnConfig,
    enabled=st.booleans(),
    provider=_text,
    vpn_type=st.sampled_from(["wireguard", "openvpn"]),
    server_countries=_text,
    server_regions=_text,
    port_forwarding=st.booleans(),
    free_only=st.booleans(),
    firewall_vpn_input_ports=_text,
    routed_apps=st.lists(st.sampled_from(_app_ids), unique=True, max_size=4),
    outbound_subnets=_text,
    custom_openvpn_config_path=_text,
)

_gid = st.none() | st.integers(min_value=0, max_value=65535)

stack_states = st.builds(
    StackState,
    apps=st.lists(st.sampled_from(_app_ids), unique=True),
    storage=storage_configs,
    vpn=vpn_configs,
    puid=st.integers(min_value=0, max_value=65535),
    pgid=st.integers(min_value=0, max_value=65535),
    username=_text,
    admin_username=_text,
    timezone=_text,
    recyclarr_preset=st.sampled_from(["hd_1080p", "uhd_4k", "both"]),
    jellyfin_hw_transcoding=st.booleans(),
    jellyfin_media_readonly=st.booleans(),
    render_gid=_gid,
    video_gid=_gid,
    docker_gid=_gid,
    schema_version=st.integers(min_value=1, max_value=10),
)


# ---------- NasShare


def test_nfs_share_label_recommends_hardlinks() -> None:
    share = NasShareFactory(description="Movies")
    assert share.display_label == "[NFS] /export/media — Movies (Recommended for hardlinks)"


def test_smb_share_label_has_no_hardlink_hint() -> None:
    share = NasShareFactory(smb=True)
    assert share.display_label == "[SMB] media"


# ---------- NasConfig


def test_nas_media_root_without_subfolder() -> None:
    assert NasConfigFactory().media_root() == "/mnt/media"


def test_nas_media_root_strips_subfolder_slashes() -> None:
    assert NasConfigFactory(subfolder="  /arr/data/ ").media_root() == "/mnt/media/arr/data"


@given(nas=nas_configs)
def test_nas_media_root_lexically_under_mount_point(nas: NasConfig) -> None:
    assert Path(nas.media_root()).is_relative_to(Path(nas.mount_point))


@pytest.mark.parametrize("subfolder", ["..", "../etc", "/../etc", "arr/../../etc", "arr/.."])
def test_nas_subfolder_with_parent_segment_is_rejected(subfolder: str) -> None:
    with pytest.raises(ValidationError, match="subfolder"):
        NasConfigFactory(mount_point="/mnt/media", subfolder=subfolder)


@pytest.mark.parametrize("subfolder", ["", "arr", "/arr/", "a/b", "..arr", "arr..", "a/./b"])
def test_nas_media_root_stays_inside_mount_point(subfolder: str) -> None:
    nas = NasConfigFactory(mount_point="/mnt/media", subfolder=subfolder)
    resolved = Path(os.path.normpath(nas.media_root()))
    assert resolved.is_relative_to(Path("/mnt/media"))


# ---------- StorageConfig


def test_local_storage_properties() -> None:
    storage = StorageConfigFactory(local_path="/data")
    assert storage.media_root == "/data"
    assert storage.mount_point is None
    assert storage.sabnzbd_download_dir_container == "/data/usenet/incomplete"


def test_nas_storage_properties() -> None:
    storage = StorageConfigFactory(on_nas=True, nas__subfolder="arr")
    assert storage.media_root == "/mnt/media/arr"
    assert storage.mount_point == "/mnt/media"
    assert storage.sabnzbd_download_dir_container == "/data/usenet/incomplete"


def test_nas_storage_local_ssd_incomplete_dir() -> None:
    storage = StorageConfigFactory(local_ssd_incomplete=True)
    assert storage.sabnzbd_download_dir_container == "/incomplete"


def test_nas_mode_without_nas_config_falls_back_to_local() -> None:
    storage = StorageConfigFactory(mode="nas", nas=None, local_path="/fallback")
    assert storage.media_root == "/fallback"
    assert storage.mount_point is None


@given(storage=storage_configs)
def test_mount_point_only_reported_for_configured_nas(storage: StorageConfig) -> None:
    if storage.mode == "nas" and storage.nas is not None:
        assert storage.mount_point == storage.nas.mount_point
        assert storage.media_root == storage.nas.media_root()
    else:
        assert storage.mount_point is None
        assert storage.media_root == storage.local_path


# ---------- VpnConfig


def test_disabled_vpn_routes_nothing() -> None:
    vpn = VpnConfigFactory(enabled=False)
    assert not vpn.routes_app("qbittorrent")


def test_enabled_vpn_routes_only_listed_apps() -> None:
    vpn = VpnConfigFactory(wireguard=True, routed_apps=["qbittorrent", "prowlarr"])
    assert vpn.routes_app("qbittorrent")
    assert vpn.routes_app("prowlarr")
    assert not vpn.routes_app("radarr")


@given(vpn=vpn_configs, app=st.sampled_from(_app_ids))
def test_routes_app_is_enabled_and_membership(vpn: VpnConfig, app: str) -> None:
    assert vpn.routes_app(app) == (vpn.enabled and app in vpn.routed_apps)


# ---------- RuntimeSecrets


def test_secrets_without_vpn_credentials() -> None:
    assert not RuntimeSecretsFactory().has_vpn_secrets


def test_secrets_with_wireguard_or_openvpn_credentials() -> None:
    assert RuntimeSecretsFactory(wireguard=True).has_vpn_secrets
    assert RuntimeSecretsFactory(openvpn=True).has_vpn_secrets
    assert RuntimeSecretsFactory(vpn_custom_openvpn_src="/tmp/x.ovpn").has_vpn_secrets


def test_jellyfin_credentials_fall_back_to_admin() -> None:
    secrets = RuntimeSecretsFactory(admin_username="boss", admin_password="pw")
    assert secrets.effective_jellyfin_username == "boss"
    assert secrets.effective_jellyfin_password == "pw"


def test_jellyfin_credentials_override_admin() -> None:
    secrets = RuntimeSecretsFactory(jellyfin_username="jf", jellyfin_password="jfpw")
    assert secrets.effective_jellyfin_username == "jf"
    assert secrets.effective_jellyfin_password == "jfpw"


def test_jellyfin_username_last_resort_is_admin() -> None:
    secrets = RuntimeSecretsFactory(admin_username="", jellyfin_username="")
    assert secrets.effective_jellyfin_username == "admin"


# ---------- StackState serialisation


@given(state=stack_states)
def test_to_dict_from_dict_round_trip(state: StackState) -> None:
    assert StackState.from_dict(state.to_dict()) == state


@given(state=stack_states)
def test_to_dict_is_json_serialisable(state: StackState) -> None:
    assert StackState.from_dict(json.loads(json.dumps(state.to_dict()))) == state


def test_from_dict_renames_jellyseerr_and_dedupes() -> None:
    state = StackState.from_dict({"apps": ["radarr", "jellyseerr", "seerr", "radarr"]})
    assert state.apps == ["radarr", "seerr"]


def test_from_dict_on_empty_dict_uses_defaults() -> None:
    state = StackState.from_dict({})
    assert state.apps == []
    assert state.storage == StorageConfig()
    assert state.vpn == VpnConfig()
    assert state.puid == 1000


def test_from_dict_ignores_non_dict_vpn() -> None:
    assert StackState.from_dict({"vpn": "garbage"}).vpn == VpnConfig()


@given(state=stack_states)
def test_save_then_load_round_trip(state: StackState) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "nested" / "state.json"
        save_state(state, path)
        assert load_state(path) == state
        assert not path.with_suffix(".json.tmp").exists()


def test_load_state_missing_file(tmp_path: Path) -> None:
    assert load_state(tmp_path / "missing.json") is None


# ---------- StateDiff


def test_first_install_diff_never_needs_stack_stop() -> None:
    diff = StateDiffFactory(is_first_install=True, storage_changed=True)
    assert not diff.needs_stack_stop_before_storage
    assert diff.has_any_changes


def test_empty_diff_has_no_changes() -> None:
    diff = StateDiffFactory()
    assert not diff.has_any_changes
    assert not diff.needs_stack_stop_before_storage


def test_storage_related_diffs_need_stack_stop() -> None:
    for flag in ("storage_changed", "nas_mount_changed", "incomplete_mode_changed"):
        diff = StateDiffFactory(**{flag: True})
        assert diff.needs_stack_stop_before_storage, flag
        assert diff.has_any_changes, flag


def test_app_only_diff_does_not_need_stack_stop() -> None:
    diff = StateDiffFactory(added_apps=["lidarr"])
    assert diff.has_any_changes
    assert not diff.needs_stack_stop_before_storage


@given(state=stack_states)
def test_diff_against_self_has_no_changes(state: StackState) -> None:
    diff = diff_states(state, state)
    assert not diff.has_any_changes
    assert diff.added_apps == []
    assert diff.removed_apps == []


@given(old=stack_states, new=stack_states)
def test_diff_app_lists_partition_correctly(old: StackState, new: StackState) -> None:
    diff = diff_states(old, new)
    assert set(diff.added_apps) == set(new.apps) - set(old.apps)
    assert set(diff.removed_apps) == set(old.apps) - set(new.apps)
    assert diff.new_media_root == new.storage.media_root
    assert diff.old_media_root == old.storage.media_root
    assert diff.vpn_changed == (old.vpn != new.vpn)


@given(new=stack_states)
def test_first_install_diff(new: StackState) -> None:
    diff = diff_states(None, new)
    assert diff.is_first_install
    assert diff.added_apps == new.apps
    assert diff.nas_mount_changed == (new.storage.mode == "nas")
    assert diff.vpn_changed == new.vpn.enabled
    assert not diff.needs_stack_stop_before_storage


def test_switching_local_to_nas_requires_stop() -> None:
    old = StackStateFactory()
    new = StackStateFactory(on_nas=True)
    diff = diff_states(old, new)
    assert diff.storage_changed
    assert diff.nas_mount_changed
    assert diff.needs_stack_stop_before_storage
