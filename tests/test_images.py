"""Tests for pinned image versions (images.toml) and the offline parts of the hygiene check."""

from __future__ import annotations

from pathlib import Path

import pytest
from arr_installer.docker.image_check import (
    CheckResult,
    check_pin,
    newest_semver,
    next_page_url,
    rewrite_tags,
    split_image,
)
from arr_installer.docker.images import (
    IMAGES_FILE,
    ImagePin,
    ImagePinError,
    image_ref,
    load_image_pins,
)
from arr_installer.docker.registry import APP_REGISTRY


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "images.toml"
    path.write_text(body)
    return path


# --------------------------------------------------------------------------- config / registry


def test_every_registry_app_is_pinned_and_never_latest() -> None:
    pins = load_image_pins()
    assert set(pins) == set(APP_REGISTRY)
    for app_id, app in APP_REGISTRY.items():
        assert app.image == pins[app_id].ref
        repo, _, tag = app.image.rpartition(":")
        assert repo and tag and tag != "latest", app.image


def test_images_file_ships_next_to_module() -> None:
    assert IMAGES_FILE.name == "images.toml" and IMAGES_FILE.is_file()


def test_load_parses_optional_fields(tmp_path: Path) -> None:
    pins = load_image_pins(
        write(
            tmp_path,
            '[images.a]\nimage = "ghcr.io/x/a"\ntag = "1.2.3"\nmajor = 1\n'
            '[images.b]\nimage = "lscr.io/linuxserver/b"\ntag = "1.0-ls1"\nstrategy = "label"\n',
        )
    )
    assert pins["a"] == ImagePin(
        app_id="a", image="ghcr.io/x/a", tag="1.2.3", strategy="semver", major=1
    )
    assert pins["b"].strategy == "label" and pins["b"].ref == "lscr.io/linuxserver/b:1.0-ls1"


@pytest.mark.parametrize(
    "body",
    [
        '[images.a]\nimage = "x/a"\ntag = "latest"\n',
        '[images.a]\nimage = "x/a"\n',
        '[images.a]\nimage = "x/a:1.0"\ntag = "1.0"\n',
        '[images.a]\nimage = "x/a"\ntag = "1.0"\nstrategy = "newest"\n',
        '[images.a]\nimage = "x/a"\ntag = "1.0"\nstrategy = "label"\nmajor = 1\n',
        '[images.a]\nimage = "x/a"\ntag = "1.0"\nmajor = "1"\n',
        "[other]\nkey = 1\n",
    ],
)
def test_load_rejects_invalid_entries(tmp_path: Path, body: str) -> None:
    with pytest.raises(ImagePinError):
        load_image_pins(write(tmp_path, body))


def test_image_ref_fails_loudly_for_unpinned_app() -> None:
    with pytest.raises(ImagePinError, match="nope"):
        image_ref({}, "nope")


# --------------------------------------------------------------------------- pure helpers


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("lscr.io/linuxserver/radarr", ("ghcr.io", "linuxserver/radarr")),
        ("ghcr.io/recyclarr/recyclarr", ("ghcr.io", "recyclarr/recyclarr")),
        ("qmcgaw/gluetun", ("docker.io", "qmcgaw/gluetun")),
        ("nginx", ("docker.io", "library/nginx")),
    ],
)
def test_split_image(image: str, expected: tuple[str, str]) -> None:
    assert split_image(image) == expected


def test_newest_semver_skips_prereleases_and_respects_v_prefix() -> None:
    tags = ["latest", "v3", "v3.41", "v3.9.0", "v3.41.3", "3.41.4-rc2", "pr-3591", "v3.10.1"]
    assert newest_semver(tags) == "v3.41.3"
    assert newest_semver(["pr-1", "latest"]) is None


def test_newest_semver_major_constraint() -> None:
    tags = ["8.7.3", "8.8.1", "8.8", "9.0.0", "9"]
    assert newest_semver(tags, major=8) == "8.8.1"
    assert newest_semver(tags) == "9.0.0"
    assert newest_semver(tags, major=7) is None


def test_next_page_url() -> None:
    base = "https://ghcr.io"
    link = '</v2/a/b/tags/list?last=x&n=1000>; rel="next"'
    assert next_page_url(link, base) == "https://ghcr.io/v2/a/b/tags/list?last=x&n=1000"
    assert next_page_url('<https://h/p>; rel="next"', base) == "https://h/p"
    assert next_page_url(None, base) is None
    assert next_page_url('<x>; rel="prev"', base) is None


def test_rewrite_tags_only_touches_named_sections_and_keeps_comments() -> None:
    text = (
        '# header\n[images.a]\nimage = "x/a"\ntag = "1.0.0"\n\n'
        '[images.b]\n# keep me\ntag = "2.0.0"\n'
    )
    out = rewrite_tags(text, {"b": "2.1.0"})
    assert out == text.replace('tag = "2.0.0"', 'tag = "2.1.0"')


# ----------------------------------------------------------------- check_pin (fake client)


class FakeClient:
    def __init__(
        self,
        tags: list[str] | None = None,
        label: str | None = None,
        digests: dict[str, str] | None = None,
    ) -> None:
        self._tags = tags or []
        self._label = label
        self._digests = digests or {}

    def tags(self, host: str, repo: str) -> list[str]:
        return self._tags

    def version_label(self, host: str, repo: str, tag: str) -> str | None:
        return self._label

    def digest(self, host: str, repo: str, tag: str) -> str:
        return self._digests.get(tag, "")


def check(pin: ImagePin, client: FakeClient) -> CheckResult:
    return check_pin(pin, client)  # type: ignore[arg-type]


def test_check_label_strategy_reports_stale() -> None:
    pin = ImagePin(
        app_id="radarr", image="lscr.io/linuxserver/radarr", tag="1.0-ls1", strategy="label"
    )
    client = FakeClient(label="1.1-ls2", digests={"1.1-ls2": "sha:x", "latest": "sha:x"})
    result = check(pin, client)
    assert result.latest == "1.1-ls2" and result.stale and not result.error


def test_check_label_strategy_digest_mismatch_is_error() -> None:
    pin = ImagePin(
        app_id="radarr", image="lscr.io/linuxserver/radarr", tag="1.0-ls1", strategy="label"
    )
    client = FakeClient(label="1.1-ls2", digests={"1.1-ls2": "sha:x", "latest": "sha:y"})
    result = check(pin, client)
    assert result.error and not result.stale


@pytest.mark.parametrize("label", [None, "latest"])
def test_check_label_strategy_without_usable_label_is_error(label: str | None) -> None:
    pin = ImagePin(app_id="g", image="qmcgaw/gluetun", tag="v1.0.0", strategy="label")
    assert check(pin, FakeClient(label=label)).error


def test_check_semver_with_major_notes_newer_major() -> None:
    pin = ImagePin(
        app_id="recyclarr",
        image="ghcr.io/recyclarr/recyclarr",
        tag="8.8.1",
        strategy="semver",
        major=8,
    )
    result = check(pin, FakeClient(tags=["8.8.1", "9.0.0"]))
    assert result.latest == "8.8.1" and not result.stale
    assert "9.0.0" in result.note


def test_check_semver_without_tags_is_error() -> None:
    pin = ImagePin(app_id="x", image="ghcr.io/x/x", tag="1.0.0")
    assert check(pin, FakeClient(tags=["latest"])).error
