"""Parity tests: every Pydantic schema must match the dataclass it mirrors."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from arr_installer import models, schemas, verify
from arr_installer.docker import image_check, images, registry, vpn
from arr_installer.system import ubuntu
from arr_installer.ui import wizard
from pydantic import BaseModel, ValidationError

from tests.factories import (
    IndexerSpecFactory,
    NasShareFactory,
    RuntimeSecretsFactory,
    StackStateFactory,
    StateDiffFactory,
    SystemInfoFactory,
)

PAIRS: list[tuple[type, type[BaseModel]]] = [
    (models.NasShare, schemas.NasShare),
    (models.NasConfig, schemas.NasConfig),
    (models.StorageConfig, schemas.StorageConfig),
    (models.VpnConfig, schemas.VpnConfig),
    (models.IndexerSpec, schemas.IndexerSpec),
    (models.RuntimeSecrets, schemas.RuntimeSecrets),
    (models.StackState, schemas.StackState),
    (models.StateDiff, schemas.StateDiff),
    (images.ImagePin, schemas.ImagePin),
    (registry.AppDefinition, schemas.AppDefinition),
    (vpn.VpnProviderSpec, schemas.VpnProviderSpec),
    (image_check.CheckResult, schemas.CheckResult),
    (ubuntu.SystemInfo, schemas.SystemInfo),
    (verify.VpnVerification, schemas.VpnVerification),
    (verify.VerificationReport, schemas.VerificationReport),
    (wizard.WizardResult, schemas.WizardResult),
]


def _defaults(dc: type) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in dataclasses.fields(dc):
        if f.default is not dataclasses.MISSING:
            out[f.name] = f.default
        elif f.default_factory is not dataclasses.MISSING:
            out[f.name] = f.default_factory()
    return out


@pytest.mark.parametrize(("dc", "schema"), PAIRS, ids=lambda c: c.__name__)
def test_same_fields_in_same_order(dc: type, schema: type[BaseModel]) -> None:
    assert [f.name for f in dataclasses.fields(dc)] == list(schema.model_fields)


@pytest.mark.parametrize(("dc", "schema"), PAIRS, ids=lambda c: c.__name__)
def test_same_defaults(dc: type, schema: type[BaseModel]) -> None:
    schema_defaults = {
        name: field.get_default(call_default_factory=True)
        for name, field in schema.model_fields.items()
        if not field.is_required()
    }
    expected = {
        k: (dataclasses.asdict(v) if dataclasses.is_dataclass(v) else v)
        for k, v in _defaults(dc).items()
    }
    actual = {
        k: (v.model_dump() if isinstance(v, BaseModel) else v) for k, v in schema_defaults.items()
    }
    assert actual == expected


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
def test_round_trip_matches_dataclass(build: Any) -> None:
    dc_obj = build()
    schema_cls = getattr(schemas, type(dc_obj).__name__)
    schema_obj = schema_cls.model_validate(dataclasses.asdict(dc_obj))
    assert schema_obj.model_dump() == dataclasses.asdict(dc_obj)


def test_stack_state_properties_match() -> None:
    dc_state = StackStateFactory(on_nas=True, with_vpn=True)
    s_state = schemas.StackState.from_dict(dc_state.to_dict())
    assert s_state.to_dict() == dc_state.to_dict()
    assert s_state.storage.media_root == dc_state.storage.media_root
    assert s_state.storage.mount_point == dc_state.storage.mount_point
    assert (
        s_state.storage.sabnzbd_download_dir_container
        == dc_state.storage.sabnzbd_download_dir_container
    )
    assert s_state.vpn.routes_app("qbittorrent") == dc_state.vpn.routes_app("qbittorrent")


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"apps": ["radarr", "jellyseerr", "seerr", "radarr"]},
        {"vpn": None, "storage": {"mode": "nas", "nas": "garbage"}},
        {"puid": "1001", "render_gid": 109, "schema_version": 2},
        {"storage": {"mode": "nas", "nas": {"protocol": "smb", "host": "h", "share_path": "m"}}},
    ],
)
def test_from_dict_matches_legacy_loader(raw: dict[str, Any]) -> None:
    assert schemas.StackState.from_dict(raw).to_dict() == models.StackState.from_dict(raw).to_dict()


def test_from_dict_ignores_unknown_keys() -> None:
    raw = {"storage": {"nas": {"protocol": "nfs", "host": "h", "share_path": "/x", "new": 1}}}
    state = schemas.StackState.from_dict(raw)
    assert state.storage.nas is not None
    assert state.storage.nas.host == "h"


def test_literal_fields_are_validated() -> None:
    with pytest.raises(ValidationError):
        schemas.StackState.from_dict({"storage": {"mode": "nsf"}})


def test_state_diff_properties_match() -> None:
    dc_diff = models.StateDiff(is_first_install=False, storage_changed=True)
    s_diff = schemas.StateDiff.model_validate(dataclasses.asdict(dc_diff))
    assert s_diff.needs_stack_stop_before_storage == dc_diff.needs_stack_stop_before_storage
    assert s_diff.has_any_changes == dc_diff.has_any_changes


def test_secrets_hidden_from_repr() -> None:
    secrets = schemas.RuntimeSecrets(admin_password="hunter2", vpn_wireguard_private_key="wgkey")
    text = repr(secrets)
    assert "hunter2" not in text
    assert "wgkey" not in text
    assert secrets.effective_jellyfin_password == "hunter2"


def test_image_pins_from_toml_match() -> None:
    for app_id, pin in images.load_image_pins().items():
        schema_pin = schemas.ImagePin.model_validate(dataclasses.asdict(pin))
        assert schema_pin.model_dump() == dataclasses.asdict(pin), app_id
        assert schema_pin.ref == pin.ref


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
def test_invalid_image_pins_rejected_like_dataclass_parser(raw: dict[str, Any]) -> None:
    with pytest.raises(images.ImagePinError):
        images._parse_pin("radarr", raw)
    with pytest.raises(ValidationError):
        schemas.ImagePin.model_validate({"app_id": "radarr", **raw})


def test_frozen_schemas_are_immutable_and_hashable() -> None:
    spec = schemas.VpnProviderSpec.model_validate(
        dataclasses.asdict(vpn.VPN_PROVIDERS["protonvpn"])
    )
    with pytest.raises(ValidationError):
        spec.id = "other"  # type: ignore[misc]
    assert hash(spec) == hash(spec.model_copy())


def test_app_registry_converts() -> None:
    for app_id, app in registry.APP_REGISTRY.items():
        schema_app = schemas.AppDefinition.model_validate(dataclasses.asdict(app))
        assert schema_app.model_dump() == dataclasses.asdict(app), app_id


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
