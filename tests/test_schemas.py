"""Tests for the Pydantic schemas in ``arr_installer.schemas``."""

from __future__ import annotations

from typing import Any

import pytest
from arr_installer import schemas
from arr_installer.docker import images, registry, vpn
from pydantic import ValidationError

from tests.factories import (
    IndexerSpecFactory,
    NasShareFactory,
    RuntimeSecretsFactory,
    StackStateFactory,
    StateDiffFactory,
    SystemInfoFactory,
)


@pytest.mark.parametrize(
    "build",
    [
        lambda: StackStateFactory(),
        lambda: StackStateFactory(on_nas=True),
        lambda: StackStateFactory(with_vpn=True),
        lambda: RuntimeSecretsFactory(wireguard=True, indexers=IndexerSpecFactory.build_batch(2)),
        lambda: StateDiffFactory(),
        lambda: SystemInfoFactory(with_gpu=True),
        lambda: NasShareFactory(smb=True),
    ],
)
def test_round_trip(build: Any) -> None:
    obj = build()
    assert type(obj).model_validate(obj.model_dump()) == obj


def test_stack_state_from_dict_round_trip() -> None:
    state = StackStateFactory(on_nas=True, with_vpn=True)
    loaded = schemas.StackState.from_dict(state.to_dict())
    assert loaded == state
    assert loaded.storage.media_root == "/mnt/media"
    assert loaded.storage.mount_point == "/mnt/media"
    assert loaded.storage.sabnzbd_download_dir_container == "/data/usenet/incomplete"
    assert loaded.vpn.routes_app("qbittorrent")


_NAS_SMB = {
    "protocol": "smb",
    "host": "h",
    "share_path": "m",
    "mount_point": "/mnt/media",
    "subfolder": "",
    "smb_username": "",
    "smb_guest": False,
}


# Expected values were captured from the legacy dataclass loader before it was removed.
@pytest.mark.parametrize(
    ("raw", "changed"),
    [
        ({}, {}),
        ({"apps": ["radarr", "jellyseerr", "seerr", "radarr"]}, {"apps": ["radarr", "seerr"]}),
        (
            {"vpn": None, "storage": {"mode": "nas", "nas": "garbage"}},
            {"storage": {"mode": "nas", "nas": None}},
        ),
        (
            {"puid": "1001", "render_gid": 109, "schema_version": 2},
            {"puid": 1001, "render_gid": 109, "schema_version": 2},
        ),
        (
            {
                "storage": {
                    "mode": "nas",
                    "nas": {"protocol": "smb", "host": "h", "share_path": "m"},
                }
            },
            {"storage": {"mode": "nas", "nas": _NAS_SMB}},
        ),
    ],
)
def test_from_dict_matches_legacy_loader(raw: dict[str, Any], changed: dict[str, Any]) -> None:
    expected = schemas.StackState(apps=[]).to_dict()
    for key, value in changed.items():
        if isinstance(value, dict):
            expected[key] = {**expected[key], **value}
        else:
            expected[key] = value
    assert schemas.StackState.from_dict(raw).to_dict() == expected


def test_from_dict_ignores_unknown_keys() -> None:
    raw = {"storage": {"nas": {"protocol": "nfs", "host": "h", "share_path": "/x", "new": 1}}}
    state = schemas.StackState.from_dict(raw)
    assert state.storage.nas is not None
    assert state.storage.nas.host == "h"


def test_from_dict_converts_numbers_for_string_fields() -> None:
    state = schemas.StackState.from_dict({"vpn": {"firewall_vpn_input_ports": 6881}})
    assert state.vpn.firewall_vpn_input_ports == "6881"


def test_literal_fields_are_validated() -> None:
    with pytest.raises(ValidationError):
        schemas.StackState.from_dict({"storage": {"mode": "nsf"}})


def test_state_diff_properties_match() -> None:
    diff = schemas.StateDiff(is_first_install=False, storage_changed=True)
    assert diff.needs_stack_stop_before_storage
    assert diff.has_any_changes
    assert not schemas.StateDiff(is_first_install=False).has_any_changes


def test_secrets_hidden_from_repr() -> None:
    secrets = schemas.RuntimeSecrets(admin_password="hunter2", vpn_wireguard_private_key="wgkey")
    text = repr(secrets)
    assert "hunter2" not in text
    assert "wgkey" not in text
    assert secrets.effective_jellyfin_password == "hunter2"


def test_image_pins_from_toml_are_schemas() -> None:
    for app_id, pin in images.load_image_pins().items():
        assert isinstance(pin, schemas.ImagePin), app_id
        assert pin.ref == f"{pin.image}:{pin.tag}"


@pytest.mark.parametrize(
    "raw",
    [
        {"image": "lscr.io/x/radarr:latest", "tag": "1.0"},
        {"image": "", "tag": "1.0"},
        {"image": "x/radarr"},
        {"image": "x/radarr", "tag": "latest"},
        {"image": "x/radarr", "tag": "1.0", "strategy": "newest"},
        {"image": "x/radarr", "tag": "1.0", "strategy": "label", "major": 5},
        {"image": "x/radarr", "tag": "1.0", "major": "5"},
    ],
)
def test_invalid_image_pins_rejected_by_parser_and_schema(raw: dict[str, Any]) -> None:
    with pytest.raises(images.ImagePinError):
        images._parse_pin("radarr", raw)
    with pytest.raises(ValidationError):
        schemas.ImagePin.model_validate({"app_id": "radarr", **raw})


def test_frozen_schemas_are_immutable_and_hashable() -> None:
    spec = vpn.VPN_PROVIDERS["protonvpn"]
    assert isinstance(spec, schemas.VpnProviderSpec)
    with pytest.raises(ValidationError):
        spec.id = "other"  # type: ignore[misc]
    assert hash(spec) == hash(spec.model_copy())


def test_app_registry_uses_schemas() -> None:
    for app_id, app in registry.APP_REGISTRY.items():
        assert isinstance(app, schemas.AppDefinition), app_id
        assert app.id == app_id


def test_check_result_stale() -> None:
    pin = schemas.ImagePin(app_id="radarr", image="x/radarr", tag="1.0")
    assert schemas.CheckResult(pin=pin, latest="1.1").stale
    assert not schemas.CheckResult(pin=pin, latest="1.0").stale
    assert not schemas.CheckResult(pin=pin, latest="1.1", error="boom").stale


def test_verification_report_all_critical_ok() -> None:
    report = schemas.VerificationReport(
        mount_ok=True,
        hardlink_ok=True,
        atomic_move_ok=True,
        app_health={"radarr": True},
        warnings=[],
        vpn=schemas.VpnVerification(healthy=True, tunnel_verified=False),
    )
    assert not report.all_critical_ok
