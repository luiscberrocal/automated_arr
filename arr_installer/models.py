"""Data models for installer configuration, state, and migration diffs.

The models are Pydantic schemas defined in :mod:`arr_installer.schemas`; this module
re-exports them so existing ``from arr_installer.models import ...`` imports keep working.
"""

from __future__ import annotations

from arr_installer.schemas import (
    IncompleteMode,
    IndexerSpec,
    MigrationAction,
    NasConfig,
    NasProtocol,
    NasShare,
    PublicAccessConfig,
    RuntimeSecrets,
    StackState,
    StateDiff,
    StorageConfig,
    StorageMode,
    VpnConfig,
    VpnType,
)

__all__ = [
    "IncompleteMode",
    "IndexerSpec",
    "MigrationAction",
    "NasConfig",
    "NasProtocol",
    "NasShare",
    "PublicAccessConfig",
    "RuntimeSecrets",
    "StackState",
    "StateDiff",
    "StorageConfig",
    "StorageMode",
    "VpnConfig",
    "VpnType",
]
