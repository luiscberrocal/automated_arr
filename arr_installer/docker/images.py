"""Pinned container image versions, loaded from ``images.toml``."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import ValidationError

from arr_installer.schemas import ImagePin

IMAGES_FILE = Path(__file__).with_name("images.toml")
STRATEGIES = ("label", "semver")


class ImagePinError(ValueError):
    """Raised when images.toml is missing an entry or contains an invalid one."""


def _parse_pin(app_id: str, raw: dict) -> ImagePin:
    image = raw.get("image")
    tag = raw.get("tag")
    strategy = raw.get("strategy", "semver")
    major = raw.get("major")
    if not isinstance(image, str) or not image or ":" in image.rsplit("/", 1)[-1]:
        raise ImagePinError(f"{app_id}: 'image' must be a repository without a tag")
    if not isinstance(tag, str) or not tag:
        raise ImagePinError(f"{app_id}: 'tag' is required")
    if tag == "latest":
        raise ImagePinError(f"{app_id}: 'latest' is not allowed; pin an explicit version")
    if strategy not in STRATEGIES:
        raise ImagePinError(f"{app_id}: 'strategy' must be one of {STRATEGIES}")
    if major is not None and (not isinstance(major, int) or strategy != "semver"):
        raise ImagePinError(f"{app_id}: 'major' must be an integer and needs strategy 'semver'")
    try:
        return ImagePin(app_id=app_id, image=image, tag=tag, strategy=strategy, major=major)
    except ValidationError as exc:
        raise ImagePinError(f"{app_id}: {exc.errors()[0]['msg']}") from exc


def load_image_pins(path: Path = IMAGES_FILE) -> dict[str, ImagePin]:
    """Parse and validate every ``[images.<app_id>]`` table in *path*."""
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    images = data.get("images")
    if not isinstance(images, dict) or not images:
        raise ImagePinError(f"{path}: no [images.<app>] tables found")
    return {app_id: _parse_pin(app_id, raw) for app_id, raw in images.items()}


def image_ref(pins: dict[str, ImagePin], app_id: str) -> str:
    """Return the pinned reference for *app_id*, failing loudly if it is not pinned."""
    try:
        return pins[app_id].ref
    except KeyError:
        raise ImagePinError(f"No image pin for '{app_id}' in {IMAGES_FILE.name}") from None
