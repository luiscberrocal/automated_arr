"""Hygiene check: are the pins in images.toml still the newest upstream versions?

Usage::

    python -m arr_installer.docker.image_check            # report, exit 1 if stale
    python -m arr_installer.docker.image_check --update   # rewrite stale tags in images.toml

Exit codes: 0 = all current (or updated), 1 = stale pins found, 2 = lookup errors.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
from rich.console import Console
from rich.table import Table

from arr_installer.docker.images import IMAGES_FILE, ImagePin, load_image_pins

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
VERSION_LABEL = "org.opencontainers.image.version"
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


# --------------------------------------------------------------------------- pure helpers


def split_image(image: str) -> tuple[str, str]:
    """Return (registry host, repository path) for API calls.

    ``lscr.io`` is a redirector in front of ghcr.io, and bare names are Docker Hub.
    """
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        host, repo = first, rest
    else:
        host, repo = "docker.io", image
    if host == "lscr.io":
        host = "ghcr.io"
    if host == "docker.io" and "/" not in repo:
        repo = f"library/{repo}"
    return host, repo


def semver_key(tag: str) -> tuple[int, int, int] | None:
    """Parse a stable ``X.Y.Z`` / ``vX.Y.Z`` tag; anything else (rc, pr-*, etc.) is None."""
    m = SEMVER_RE.match(tag)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def newest_semver(tags: list[str], major: int | None = None) -> str | None:
    """Highest stable semver tag, optionally restricted to one major version."""
    best: tuple[tuple[int, int, int], str] | None = None
    for tag in tags:
        key = semver_key(tag)
        if key is None or (major is not None and key[0] != major):
            continue
        if best is None or key > best[0]:
            best = (key, tag)
    return best[1] if best else None


def next_page_url(link_header: str | None, base: str) -> str | None:
    """Follow the registry's ``Link: <...>; rel="next"`` pagination header."""
    if not link_header:
        return None
    m = _LINK_NEXT_RE.search(link_header)
    if not m:
        return None
    url = m.group(1)
    return base + url if url.startswith("/") else url


def rewrite_tags(text: str, updates: dict[str, str]) -> str:
    """Replace the ``tag = "..."`` line inside each ``[images.<app>]`` table in *updates*.

    Line-based so that comments and layout in images.toml are preserved.
    """
    section: str | None = None
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        header = re.match(r"^\s*\[images\.([\w-]+)\]\s*$", line)
        if header:
            section = header.group(1)
        elif line.lstrip().startswith("["):
            section = None
        elif section in updates and re.match(r"^\s*tag\s*=", line):
            newline = "\n" if line.endswith("\n") else ""
            line = f'tag = "{updates[section]}"{newline}'
        out.append(line)
    return "".join(out)


# --------------------------------------------------------------------------- registry client


class RegistryClient:
    """Minimal anonymous OCI registry client (ghcr.io and Docker Hub)."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self.http = client or httpx.Client(timeout=30, follow_redirects=True)
        self._tokens: dict[tuple[str, str], str] = {}

    @staticmethod
    def _base(host: str) -> str:
        return "https://registry-1.docker.io" if host == "docker.io" else f"https://{host}"

    def _token(self, host: str, repo: str) -> str:
        key = (host, repo)
        if key not in self._tokens:
            if host == "docker.io":
                url = (
                    "https://auth.docker.io/token?service=registry.docker.io"
                    f"&scope=repository:{repo}:pull"
                )
            else:
                url = f"https://{host}/token?scope=repository:{repo}:pull"
            resp = self.http.get(url)
            resp.raise_for_status()
            self._tokens[key] = resp.json()["token"]
        return self._tokens[key]

    def _get(self, host: str, repo: str, url: str, accept: str | None = None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token(host, repo)}"}
        if accept:
            headers["Accept"] = accept
        resp = self.http.get(url, headers=headers)
        resp.raise_for_status()
        return resp

    def tags(self, host: str, repo: str) -> list[str]:
        base = self._base(host)
        url: str | None = f"{base}/v2/{repo}/tags/list?n=1000"
        tags: list[str] = []
        while url:
            resp = self._get(host, repo, url)
            tags.extend(resp.json().get("tags") or [])
            url = next_page_url(resp.headers.get("link"), base)
        return tags

    def digest(self, host: str, repo: str, tag: str) -> str:
        url = f"{self._base(host)}/v2/{repo}/manifests/{tag}"
        resp = self._get(host, repo, url, MANIFEST_ACCEPT)
        return resp.headers.get("docker-content-digest", "")

    def version_label(self, host: str, repo: str, tag: str) -> str | None:
        """Read the OCI version label of *tag* (linux/amd64 variant for multi-arch)."""
        base = self._base(host)
        manifest = self._get(host, repo, f"{base}/v2/{repo}/manifests/{tag}", MANIFEST_ACCEPT)
        data = manifest.json()
        if "manifests" in data:
            entries = data["manifests"]
            chosen = next(
                (
                    m
                    for m in entries
                    if m.get("platform", {}).get("os") == "linux"
                    and m.get("platform", {}).get("architecture") == "amd64"
                ),
                entries[0],
            )
            url = f"{base}/v2/{repo}/manifests/{chosen['digest']}"
            data = self._get(host, repo, url, MANIFEST_ACCEPT).json()
        config = self._get(host, repo, f"{base}/v2/{repo}/blobs/{data['config']['digest']}")
        labels = config.json().get("config", {}).get("Labels") or {}
        return labels.get(VERSION_LABEL)


# --------------------------------------------------------------------------- checking


@dataclass
class CheckResult:
    pin: ImagePin
    latest: str | None = None
    note: str = ""
    error: str = ""

    @property
    def stale(self) -> bool:
        return not self.error and self.latest is not None and self.latest != self.pin.tag


def check_pin(pin: ImagePin, client: RegistryClient) -> CheckResult:
    host, repo = split_image(pin.image)
    result = CheckResult(pin=pin)
    try:
        if pin.strategy == "label":
            version = client.version_label(host, repo, "latest")
            if not version or version == "latest":
                result.error = f"`latest` has no usable {VERSION_LABEL} label"
            elif client.digest(host, repo, version) != client.digest(host, repo, "latest"):
                result.error = f"tag {version} does not match the `latest` digest"
            else:
                result.latest = version
        else:
            tags = client.tags(host, repo)
            result.latest = newest_semver(tags, pin.major)
            if result.latest is None:
                result.error = "no stable X.Y.Z tags found"
            elif pin.major is not None:
                overall = newest_semver(tags)
                if overall and overall != result.latest:
                    result.note = f"new major available: {overall} (pinned to major {pin.major})"
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    return result


def render(results: list[CheckResult], console: Console) -> None:
    table = Table(title="Container image pins")
    for col in ("App", "Image", "Pinned", "Latest", "Status"):
        table.add_column(col)
    for r in results:
        if r.error:
            status = f"[red]error[/red] {r.error}"
        elif r.stale:
            status = "[yellow]update available[/yellow]"
        else:
            status = "[green]current[/green]"
        if r.note:
            status += f"\n[dim]{r.note}[/dim]"
        table.add_row(r.pin.app_id, r.pin.image, r.pin.tag, r.latest or "-", status)
    console.print(table)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", type=Path, default=IMAGES_FILE, help="images.toml to check")
    parser.add_argument("--update", action="store_true", help="rewrite stale tags in the file")
    args = parser.parse_args(argv)

    console = Console()
    pins = load_image_pins(args.file)
    client = RegistryClient()
    results = [check_pin(pin, client) for pin in pins.values()]
    render(results, console)

    stale = {r.pin.app_id: r.latest for r in results if r.stale and r.latest}
    errors = [r for r in results if r.error]
    if stale and args.update:
        args.file.write_text(rewrite_tags(args.file.read_text(), stale))
        console.print(f"[green]Updated {len(stale)} pin(s) in {args.file}[/green]")
    elif stale:
        console.print(
            f"[yellow]{len(stale)} pin(s) are behind upstream.[/yellow] Run with --update."
        )
    if errors:
        return 2
    return 1 if stale and not args.update else 0


if __name__ == "__main__":
    sys.exit(main())
