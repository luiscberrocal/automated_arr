"""Tests for RegistryClient against a fake OCI registry served by httpx.MockTransport."""

from __future__ import annotations

from collections.abc import Callable, Mapping

import httpx
import pytest
from arr_installer.docker.image_check import (
    MANIFEST_ACCEPT,
    VERSION_LABEL,
    RegistryClient,
    check_pin,
)
from arr_installer.docker.images import ImagePin

Handler = Callable[[httpx.Request], httpx.Response]


class FakeRegistry:
    """Routes requests by full URL (without query) and records every request seen."""

    def __init__(self, routes: Mapping[str, Handler | httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        route = self.routes.get(key)
        if route is None:
            return httpx.Response(404, json={"errors": [{"code": "NOT_FOUND"}]})
        return route(request) if callable(route) else route

    def client(self) -> RegistryClient:
        return RegistryClient(httpx.Client(transport=httpx.MockTransport(self)))

    def paths(self, host: str | None = None) -> list[str]:
        return [r.url.path for r in self.requests if host is None or r.url.host == host]


GHCR_TOKEN = "https://ghcr.io/token"
HUB_TOKEN = "https://auth.docker.io/token"
GHCR = "https://ghcr.io/v2/linuxserver/radarr"
HUB = "https://registry-1.docker.io/v2/library/nginx"


def token(value: str = "tok") -> httpx.Response:
    return httpx.Response(200, json={"token": value})


# --------------------------------------------------------------------------- tokens


def test_ghcr_token_request_scope_and_bearer_header() -> None:
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token("gh-tok"),
            f"{GHCR}/tags/list": httpx.Response(200, json={"tags": ["1.0.0"]}),
        }
    )
    assert reg.client().tags("ghcr.io", "linuxserver/radarr") == ["1.0.0"]

    token_req, tags_req = reg.requests
    assert token_req.url.params["scope"] == "repository:linuxserver/radarr:pull"
    assert "Authorization" not in token_req.headers
    assert tags_req.headers["Authorization"] == "Bearer gh-tok"
    assert tags_req.url.params["n"] == "1000"
    assert "Accept" not in tags_req.headers or tags_req.headers["Accept"] != MANIFEST_ACCEPT


def test_docker_hub_uses_auth_service_and_registry_1_host() -> None:
    reg = FakeRegistry(
        {
            HUB_TOKEN: token("hub-tok"),
            f"{HUB}/tags/list": httpx.Response(200, json={"tags": ["1.27.0"]}),
        }
    )
    assert reg.client().tags("docker.io", "library/nginx") == ["1.27.0"]

    token_req, tags_req = reg.requests
    assert token_req.url.host == "auth.docker.io"
    assert token_req.url.params["service"] == "registry.docker.io"
    assert token_req.url.params["scope"] == "repository:library/nginx:pull"
    assert tags_req.url.host == "registry-1.docker.io"
    assert tags_req.headers["Authorization"] == "Bearer hub-tok"


def test_token_is_cached_per_host_and_repo() -> None:
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token(),
            f"{GHCR}/tags/list": httpx.Response(200, json={"tags": []}),
            "https://ghcr.io/v2/other/repo/tags/list": httpx.Response(200, json={"tags": []}),
        }
    )
    client = reg.client()
    client.tags("ghcr.io", "linuxserver/radarr")
    client.tags("ghcr.io", "linuxserver/radarr")
    client.tags("ghcr.io", "other/repo")

    token_scopes = [r.url.params["scope"] for r in reg.requests if r.url.path == "/token"]
    assert token_scopes == [
        "repository:linuxserver/radarr:pull",
        "repository:other/repo:pull",
    ]


def test_token_http_error_raises() -> None:
    reg = FakeRegistry({GHCR_TOKEN: httpx.Response(401)})
    with pytest.raises(httpx.HTTPStatusError):
        reg.client().tags("ghcr.io", "linuxserver/radarr")


def test_token_response_without_token_field_raises_key_error() -> None:
    reg = FakeRegistry({GHCR_TOKEN: httpx.Response(200, json={"access_token": "x"})})
    with pytest.raises(KeyError):
        reg.client().tags("ghcr.io", "linuxserver/radarr")


# --------------------------------------------------------------------------- tags


def test_tags_follows_relative_and_absolute_link_pagination() -> None:
    def page(request: httpx.Request) -> httpx.Response:
        last = request.url.params.get("last")
        if last is None:
            return httpx.Response(
                200,
                json={"tags": ["1.0.0", "1.1.0"]},
                headers={"Link": '</v2/linuxserver/radarr/tags/list?n=2&last=1.1.0>; rel="next"'},
            )
        if last == "1.1.0":
            return httpx.Response(
                200,
                json={"tags": ["2.0.0"]},
                headers={
                    "Link": (
                        "<https://ghcr.io/v2/linuxserver/radarr/tags/list?n=2&last=2.0.0>;"
                        ' rel="next"'
                    )
                },
            )
        return httpx.Response(200, json={"tags": None})

    reg = FakeRegistry({GHCR_TOKEN: token(), f"{GHCR}/tags/list": page})
    assert reg.client().tags("ghcr.io", "linuxserver/radarr") == ["1.0.0", "1.1.0", "2.0.0"]

    pages = [r.url.params.get("last") for r in reg.requests if r.url.path.endswith("/list")]
    assert pages == [None, "1.1.0", "2.0.0"]
    assert all(r.headers["Authorization"] == "Bearer tok" for r in reg.requests[1:])


def test_tags_missing_key_is_empty_list() -> None:
    reg = FakeRegistry({GHCR_TOKEN: token(), f"{GHCR}/tags/list": httpx.Response(200, json={})})
    assert reg.client().tags("ghcr.io", "linuxserver/radarr") == []


def test_tags_http_error_raises() -> None:
    reg = FakeRegistry({GHCR_TOKEN: token(), f"{GHCR}/tags/list": httpx.Response(500)})
    with pytest.raises(httpx.HTTPStatusError):
        reg.client().tags("ghcr.io", "linuxserver/radarr")


# --------------------------------------------------------------------------- digest


def test_digest_reads_header_and_sends_manifest_accept() -> None:
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token(),
            f"{GHCR}/manifests/1.0.0": httpx.Response(
                200, json={}, headers={"Docker-Content-Digest": "sha256:abc"}
            ),
        }
    )
    assert reg.client().digest("ghcr.io", "linuxserver/radarr", "1.0.0") == "sha256:abc"
    assert reg.requests[-1].headers["Accept"] == MANIFEST_ACCEPT


def test_digest_without_header_is_empty_string() -> None:
    reg = FakeRegistry(
        {GHCR_TOKEN: token(), f"{GHCR}/manifests/1.0.0": httpx.Response(200, json={})}
    )
    assert reg.client().digest("ghcr.io", "linuxserver/radarr", "1.0.0") == ""


# --------------------------------------------------------------------------- version_label


def config_blob(labels: dict[str, str] | None) -> httpx.Response:
    return httpx.Response(200, json={"config": {"Labels": labels}})


def test_version_label_single_arch_manifest() -> None:
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token(),
            f"{GHCR}/manifests/latest": httpx.Response(
                200, json={"config": {"digest": "sha256:cfg"}}
            ),
            f"{GHCR}/blobs/sha256:cfg": config_blob({VERSION_LABEL: "5.1.0-ls2"}),
        }
    )
    assert reg.client().version_label("ghcr.io", "linuxserver/radarr", "latest") == "5.1.0-ls2"

    manifest_req, blob_req = reg.requests[1:]
    assert manifest_req.headers["Accept"] == MANIFEST_ACCEPT
    assert "Accept" not in blob_req.headers or blob_req.headers["Accept"] != MANIFEST_ACCEPT


def test_version_label_multi_arch_picks_linux_amd64() -> None:
    index = {
        "manifests": [
            {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": "sha256:win", "platform": {"os": "windows", "architecture": "amd64"}},
            {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
        ]
    }
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token(),
            f"{GHCR}/manifests/latest": httpx.Response(200, json=index),
            f"{GHCR}/manifests/sha256:amd": httpx.Response(
                200, json={"config": {"digest": "sha256:amdcfg"}}
            ),
            f"{GHCR}/blobs/sha256:amdcfg": config_blob({VERSION_LABEL: "5.2.0"}),
        }
    )
    assert reg.client().version_label("ghcr.io", "linuxserver/radarr", "latest") == "5.2.0"
    assert reg.paths("ghcr.io")[1:] == [
        "/v2/linuxserver/radarr/manifests/latest",
        "/v2/linuxserver/radarr/manifests/sha256:amd",
        "/v2/linuxserver/radarr/blobs/sha256:amdcfg",
    ]


def test_version_label_multi_arch_without_amd64_falls_back_to_first() -> None:
    index = {
        "manifests": [
            {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": "sha256:attest"},
        ]
    }
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token(),
            f"{GHCR}/manifests/latest": httpx.Response(200, json=index),
            f"{GHCR}/manifests/sha256:arm": httpx.Response(
                200, json={"config": {"digest": "sha256:armcfg"}}
            ),
            f"{GHCR}/blobs/sha256:armcfg": config_blob({VERSION_LABEL: "5.2.0"}),
        }
    )
    assert reg.client().version_label("ghcr.io", "linuxserver/radarr", "latest") == "5.2.0"


@pytest.mark.parametrize(
    "blob",
    [
        {"config": {"Labels": None}},
        {"config": {"Labels": {"other": "x"}}},
        {"config": {}},
        {},
    ],
)
def test_version_label_missing_is_none(blob: dict) -> None:
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token(),
            f"{GHCR}/manifests/latest": httpx.Response(
                200, json={"config": {"digest": "sha256:cfg"}}
            ),
            f"{GHCR}/blobs/sha256:cfg": httpx.Response(200, json=blob),
        }
    )
    assert reg.client().version_label("ghcr.io", "linuxserver/radarr", "latest") is None


def test_version_label_manifest_without_config_raises_key_error() -> None:
    reg = FakeRegistry(
        {GHCR_TOKEN: token(), f"{GHCR}/manifests/latest": httpx.Response(200, json={})}
    )
    with pytest.raises(KeyError):
        reg.client().version_label("ghcr.io", "linuxserver/radarr", "latest")


# --------------------------------------------------------------------------- check_pin end-to-end


def test_check_pin_label_strategy_end_to_end() -> None:
    manifest = httpx.Response(
        200,
        json={"config": {"digest": "sha256:cfg"}},
        headers={"Docker-Content-Digest": "sha256:same"},
    )
    reg = FakeRegistry(
        {
            GHCR_TOKEN: token(),
            f"{GHCR}/manifests/latest": manifest,
            f"{GHCR}/manifests/5.1.0-ls2": manifest,
            f"{GHCR}/blobs/sha256:cfg": config_blob({VERSION_LABEL: "5.1.0-ls2"}),
        }
    )
    pin = ImagePin(
        app_id="radarr", image="lscr.io/linuxserver/radarr", tag="5.0.0-ls1", strategy="label"
    )
    result = check_pin(pin, reg.client())
    assert result.latest == "5.1.0-ls2" and result.stale and not result.error
    # lscr.io is resolved to ghcr.io, and one token covers every call for the repo.
    assert {r.url.host for r in reg.requests} == {"ghcr.io"}
    assert reg.paths().count("/token") == 1


def test_check_pin_semver_on_docker_hub_end_to_end() -> None:
    reg = FakeRegistry(
        {
            HUB_TOKEN: token(),
            f"{HUB}/tags/list": httpx.Response(
                200, json={"tags": ["1.26.0", "1.27.3", "1.28.0-rc1", "latest"]}
            ),
        }
    )
    pin = ImagePin(app_id="nginx", image="nginx", tag="1.26.0")
    result = check_pin(pin, reg.client())
    assert result.latest == "1.27.3" and result.stale and not result.error


@pytest.mark.parametrize(
    ("routes", "error_prefix"),
    [
        ({GHCR_TOKEN: httpx.Response(403)}, "HTTPStatusError"),
        ({GHCR_TOKEN: httpx.Response(200, json={})}, "KeyError"),
        (
            {GHCR_TOKEN: token(), f"{GHCR}/tags/list": httpx.Response(200, text="not json")},
            "JSONDecodeError",
        ),
    ],
)
def test_check_pin_reports_registry_failures_as_errors(
    routes: dict[str, httpx.Response], error_prefix: str
) -> None:
    pin = ImagePin(app_id="radarr", image="ghcr.io/linuxserver/radarr", tag="1.0.0")
    result = check_pin(pin, FakeRegistry(routes).client())
    assert result.error and result.error.startswith(error_prefix)
    assert result.latest is None and not result.stale


def test_check_pin_reports_transport_errors() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    client = RegistryClient(httpx.Client(transport=httpx.MockTransport(boom)))
    pin = ImagePin(app_id="radarr", image="ghcr.io/linuxserver/radarr", tag="1.0.0")
    result = check_pin(pin, client)
    assert result.error == "ConnectError: no route to host"
