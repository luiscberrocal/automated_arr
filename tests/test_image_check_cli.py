"""The image_check command: report rendering, exit codes and --update rewriting."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from arr_installer.docker import image_check
from arr_installer.docker.image_check import CheckResult, check_pin, main, render
from arr_installer.docker.images import ImagePin
from rich.console import Console

IMAGES = """\
# pinned images
[images.radarr]
image = "ghcr.io/x/radarr"
tag = "1.0.0"

[images.sonarr]
image = "ghcr.io/x/sonarr"
tag = "2.0.0"
"""


class FakeRegistry:
    """Per-repository tag lists; a repository mapped to an exception raises it."""

    def __init__(self, tags: dict[str, list[str] | Exception]) -> None:
        self._tags = tags

    def tags(self, host: str, repo: str) -> list[str]:
        value = self._tags[repo]
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture
def images_file(tmp_path: Path) -> Path:
    path = tmp_path / "images.toml"
    path.write_text(IMAGES)
    return path


def _use_registry(monkeypatch: pytest.MonkeyPatch, tags: dict[str, list[str] | Exception]) -> None:
    monkeypatch.setattr(image_check, "RegistryClient", lambda: FakeRegistry(tags))


def test_all_current_exits_zero(
    images_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_registry(monkeypatch, {"x/radarr": ["1.0.0"], "x/sonarr": ["2.0.0", "2.0.0-rc1"]})
    assert main(["--file", str(images_file)]) == 0
    out = capsys.readouterr().out
    assert "current" in out and "behind upstream" not in out
    assert images_file.read_text() == IMAGES


def test_stale_pins_exit_one_without_touching_the_file(
    images_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_registry(monkeypatch, {"x/radarr": ["1.0.0", "1.2.0"], "x/sonarr": ["2.0.0"]})
    assert main(["--file", str(images_file)]) == 1
    assert "1 pin(s) are behind upstream" in capsys.readouterr().out
    assert images_file.read_text() == IMAGES


def test_update_rewrites_stale_tags_and_exits_zero(
    images_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_registry(monkeypatch, {"x/radarr": ["1.2.0"], "x/sonarr": ["2.1.0"]})
    assert main(["--file", str(images_file), "--update"]) == 0
    assert "Updated 2 pin(s)" in capsys.readouterr().out
    text = images_file.read_text()
    assert 'tag = "1.2.0"' in text and 'tag = "2.1.0"' in text
    assert text.startswith("# pinned images\n")


def test_lookup_errors_exit_two_even_when_updating(
    images_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = httpx.Request("GET", "https://ghcr.io")
    _use_registry(
        monkeypatch,
        {
            "x/radarr": httpx.ConnectError("offline", request=request),
            "x/sonarr": ["2.1.0"],
        },
    )
    assert main(["--file", str(images_file), "--update"]) == 2
    # The healthy pin is still updated
    assert 'tag = "2.1.0"' in images_file.read_text()


@pytest.mark.parametrize(
    "exc", [KeyError("token"), ValueError("bad json"), httpx.ReadTimeout("slow")]
)
def test_check_pin_turns_lookup_failures_into_errors(exc: Exception) -> None:
    pin = ImagePin(app_id="a", image="ghcr.io/x/a", tag="1.0.0")
    result = check_pin(pin, FakeRegistry({"x/a": exc}))  # type: ignore[arg-type]
    assert result.error.startswith(type(exc).__name__)
    assert result.latest is None and not result.stale


def test_render_shows_every_status_and_note() -> None:
    def pin(app: str, tag: str = "1.0.0") -> ImagePin:
        return ImagePin(app_id=app, image=f"ghcr.io/x/{app}", tag=tag)

    results = [
        CheckResult(pin=pin("ok"), latest="1.0.0"),
        CheckResult(pin=pin("old"), latest="1.1.0", note="new major available: 2.0.0"),
        CheckResult(pin=pin("bad"), error="no stable X.Y.Z tags found"),
    ]
    console = Console(record=True, width=200)
    render(results, console)
    out = console.export_text()
    assert "current" in out
    assert "update available" in out
    assert "error no stable X.Y.Z tags found" in out
    assert "new major available: 2.0.0" in out
    # Missing upstream version shows as a dash
    assert "│ -" in out
