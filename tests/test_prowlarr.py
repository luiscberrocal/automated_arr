"""Prowlarr configurator: app sync, FlareSolverr proxy and indexer upserts against a fake API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from arr_installer.configurators import prowlarr
from arr_installer.configurators.arr_common import ArrApiClient
from arr_installer.configurators.prowlarr import (
    _ensure_flaresolverr_proxy,
    _extract_prowlarr_error,
    _upsert_indexers,
    configure_prowlarr,
)
from arr_installer.models import IndexerSpec
from rich.console import Console

Route = tuple[str, str]  # (method, endpoint without /api/v1/ and query)
Reply = Any  # JSON body, an httpx.Response, an exception, or a callable(request) -> any of those


class FakeProwlarr:
    """Answers /api/v1/<endpoint> from a route table and records every write."""

    def __init__(self, routes: dict[Route, Reply] | None = None) -> None:
        self.routes: dict[Route, Reply] = {
            ("GET", "applications"): [],
            ("GET", "applications/schema"): [],
            ("GET", "indexer"): [],
            ("GET", "indexer/schema"): [],
            ("GET", "appprofile"): [{"id": 7}],
            ("GET", "tag"): [],
            ("POST", "tag"): {"id": 3, "label": "flaresolverr"},
            ("GET", "indexerproxy"): [],
            ("GET", "indexerproxy/schema"): [],
        }
        self.routes.update(routes or {})
        self.writes: list[tuple[str, str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.removeprefix("/api/v1/")
        if request.url.query:
            endpoint += "?" + request.url.query.decode()
        if request.method != "GET":
            body = json.loads(request.content) if request.content else None
            self.writes.append((request.method, endpoint, body))
        reply = self.routes.get((request.method, endpoint))
        if callable(reply):
            reply = reply(request)
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        if reply is None:
            return httpx.Response(200)
        return httpx.Response(200, json=reply)

    def api(self) -> ArrApiClient:
        return ArrApiClient(
            "http://p",
            "key",
            api_version="v1",
            client=httpx.Client(transport=httpx.MockTransport(self)),
        )

    def writes_to(self, method: str, prefix: str) -> list[Any]:
        return [b for m, ep, b in self.writes if m == method and ep.startswith(prefix)]


def _console() -> Console:
    return Console(record=True, width=300)


def _spec(**kwargs: Any) -> IndexerSpec:
    defaults: dict[str, Any] = {
        "schema_name": "Generic Newznab",
        "display_name": "MyIndexer",
        "protocol": "usenet",
    }
    return IndexerSpec(**(defaults | kwargs))


# ---------------------------------------------------------------- _extract_prowlarr_error


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            httpx.Response(400, json=[{"errorMessage": "bad key"}, {"errorMessage": " "}, "x"]),
            "bad key",
        ),
        (
            httpx.Response(400, json=[{"errorMessage": "a"}, {"errorMessage": "b"}]),
            "a; b",
        ),
        (httpx.Response(400, json=[{"other": 1}]), "HTTP 400"),
        (httpx.Response(400, json={"message": "Unable to connect"}), "Unable to connect"),
        (httpx.Response(400, json={"message": ""}), "HTTP 400"),
        (httpx.Response(502, text="<html>bad gateway</html>"), "HTTP 502"),
    ],
)
def test_extract_prowlarr_error(response: httpx.Response, expected: str) -> None:
    assert _extract_prowlarr_error(response) == expected


# ---------------------------------------------------------------- _upsert_indexers


_NEWZNAB_SCHEMA = {
    "name": "Generic Newznab",
    "indexerUrls": ["https://default.example"],
    "fields": [
        {"name": "baseUrl", "value": ""},
        {"name": "apiKey", "value": ""},
        {"name": "other", "value": 1},
    ],
}


def _fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {f["name"]: f.get("value") for f in payload["fields"]}


def test_upsert_indexers_with_nothing_selected_makes_no_calls() -> None:
    fake = FakeProwlarr()
    assert _upsert_indexers(fake.api(), [], _console()) == []
    assert fake.writes == []


def test_new_indexer_is_created_from_schema_with_defaults() -> None:
    fake = FakeProwlarr({("GET", "indexer/schema"): [_NEWZNAB_SCHEMA]})
    added = _upsert_indexers(fake.api(), [_spec(api_key="secret")], _console())
    assert added == ["MyIndexer"]
    [payload] = fake.writes_to("POST", "indexer")
    assert payload["name"] == "MyIndexer" and payload["enable"] is True
    assert payload["appProfileId"] == 7
    # The first default mirror fills an empty baseUrl
    assert _fields(payload) == {
        "baseUrl": "https://default.example",
        "apiKey": "secret",
        "other": 1,
    }


def test_explicit_base_url_wins_and_profile_defaults_to_one() -> None:
    fake = FakeProwlarr({("GET", "indexer/schema"): [_NEWZNAB_SCHEMA], ("GET", "appprofile"): []})
    _upsert_indexers(fake.api(), [_spec(base_url="https://mine.example")], _console())
    [payload] = fake.writes_to("POST", "indexer")
    assert payload["appProfileId"] == 1
    # No api key given: the field keeps its value
    assert _fields(payload)["baseUrl"] == "https://mine.example"
    assert _fields(payload)["apiKey"] == ""


def test_existing_indexer_is_updated_in_place() -> None:
    existing = {
        "id": 12,
        "name": "myindexer",
        "appProfileId": 4,
        "fields": [{"name": "baseUrl", "value": "https://kept.example"}],
        "indexerUrls": ["https://default.example"],
    }
    fake = FakeProwlarr({("GET", "indexer"): [existing]})
    assert _upsert_indexers(fake.api(), [_spec()], _console()) == ["MyIndexer"]
    [payload] = fake.writes_to("PUT", "indexer/12")
    assert payload["appProfileId"] == 4
    assert _fields(payload)["baseUrl"] == "https://kept.example"
    assert fake.writes_to("POST", "indexer") == []


def test_unknown_indexer_schema_is_skipped_with_warning() -> None:
    fake = FakeProwlarr()
    console = _console()
    assert _upsert_indexers(fake.api(), [_spec(schema_name="Nope")], console) == []
    assert "schema 'Nope' not found" in console.export_text()


def test_cloudflare_indexers_get_the_flaresolverr_tag() -> None:
    schemas = [
        {"name": "1337x", "tags": [1], "fields": [{"name": "info_flaresolverr"}]},
        {"name": "YTS", "fields": [{"name": "baseUrl", "value": "https://yts.example"}]},
    ]
    fake = FakeProwlarr({("GET", "indexer/schema"): schemas})
    specs = [
        _spec(schema_name="1337x", display_name="1337x", protocol="torrent"),
        _spec(schema_name="YTS", display_name="YTS", protocol="torrent"),
    ]
    _upsert_indexers(fake.api(), specs, _console(), flaresolverr_tag_id=5)
    tagged, untagged = fake.writes_to("POST", "indexer")
    assert tagged["tags"] == [1, 5]
    assert "tags" not in untagged


def test_failed_indexer_test_is_retried_with_force_save() -> None:
    fake = FakeProwlarr(
        {
            ("GET", "indexer/schema"): [_NEWZNAB_SCHEMA],
            ("POST", "indexer"): httpx.Response(400, json=[{"errorMessage": "test failed"}]),
        }
    )
    added = _upsert_indexers(fake.api(), [_spec()], _console())
    assert added == ["MyIndexer (saved; check key/mirror)"]
    assert [ep for _, ep, _ in fake.writes] == ["indexer", "indexer?forceSave=true"]


def test_force_save_on_existing_indexer_uses_put() -> None:
    fake = FakeProwlarr(
        {
            ("GET", "indexer"): [{"id": 2, "name": "MyIndexer", "fields": []}],
            ("PUT", "indexer/2"): httpx.Response(400, json={"message": "x"}),
        }
    )
    _upsert_indexers(fake.api(), [_spec()], _console())
    assert [(m, ep) for m, ep, _ in fake.writes] == [
        ("PUT", "indexer/2"),
        ("PUT", "indexer/2?forceSave=true"),
    ]


def test_indexer_rejected_even_with_force_save_is_reported() -> None:
    rejection = httpx.Response(400, json=[{"errorMessage": "Invalid API Key"}])
    fake = FakeProwlarr(
        {
            ("GET", "indexer/schema"): [_NEWZNAB_SCHEMA],
            ("POST", "indexer"): rejection,
            ("POST", "indexer?forceSave=true"): rejection,
        }
    )
    console = _console()
    assert _upsert_indexers(fake.api(), [_spec()], console) == []
    out = console.export_text()
    assert "Could not auto-add indexer MyIndexer" in out
    assert "Invalid API Key" in out


@pytest.mark.parametrize(
    "routes",
    [
        {("POST", "indexer"): httpx.Response(500)},
        {
            ("POST", "indexer"): httpx.Response(400),
            ("POST", "indexer?forceSave=true"): httpx.Response(500),
        },
    ],
)
def test_server_errors_while_adding_indexers_propagate(routes: dict[Route, Reply]) -> None:
    fake = FakeProwlarr({("GET", "indexer/schema"): [_NEWZNAB_SCHEMA], **routes})
    with pytest.raises(httpx.HTTPStatusError):
        _upsert_indexers(fake.api(), [_spec()], _console())


def test_indexer_test_timeout_is_reported_and_others_continue() -> None:
    def post_indexer(request: httpx.Request) -> Reply:
        name = json.loads(request.content)["name"]
        if name == "Slow":
            return httpx.ReadTimeout("slow", request=request)
        return {}

    fake = FakeProwlarr(
        {("GET", "indexer/schema"): [_NEWZNAB_SCHEMA], ("POST", "indexer"): post_indexer}
    )
    console = _console()
    added = _upsert_indexers(
        fake.api(), [_spec(display_name="Slow"), _spec(display_name="Fast")], console
    )
    assert added == ["Fast"]
    assert "Timed out testing indexer Slow" in console.export_text()


# ---------------------------------------------------------------- _ensure_flaresolverr_proxy


_PROXY_SCHEMA = {
    "implementation": "FlareSolverr",
    "fields": [{"name": "host", "value": ""}, {"name": "requestTimeout", "value": 30}, {}],
}


def test_flaresolverr_proxy_and_tag_are_created() -> None:
    fake = FakeProwlarr({("GET", "indexerproxy/schema"): [_PROXY_SCHEMA]})
    tag_id = _ensure_flaresolverr_proxy(
        fake.api(), flaresolverr_url="http://flaresolverr:8191", console=_console()
    )
    assert tag_id == 3
    assert fake.writes_to("POST", "tag") == [{"label": "flaresolverr"}]
    [payload] = fake.writes_to("POST", "indexerproxy")
    assert payload["name"] == "FlareSolverr" and payload["tags"] == [3]
    assert payload["fields"][:2] == [
        {"name": "host", "value": "http://flaresolverr:8191"},
        {"name": "requestTimeout", "value": 60},
    ]


def test_existing_flaresolverr_proxy_and_tag_are_reused() -> None:
    fake = FakeProwlarr(
        {
            ("GET", "tag"): [{"id": 9, "label": "FlareSolverr"}],
            ("GET", "indexerproxy"): [
                {"id": 4, "implementation": "FlareSolverr", "tags": [1], "fields": []}
            ],
        }
    )
    assert _ensure_flaresolverr_proxy(fake.api(), flaresolverr_url="u", console=_console()) == 9
    assert fake.writes_to("POST", "") == []
    [payload] = fake.writes_to("PUT", "indexerproxy/4")
    assert payload["tags"] == [1, 9]


def test_missing_flaresolverr_proxy_schema_is_skipped() -> None:
    fake = FakeProwlarr()
    console = _console()
    assert _ensure_flaresolverr_proxy(fake.api(), flaresolverr_url="u", console=console) is None
    assert "FlareSolverr proxy schema not found" in console.export_text()


# ---------------------------------------------------------------- configure_prowlarr


def _write_xml(config_dir: Path) -> None:
    d = config_dir / "prowlarr"
    d.mkdir(parents=True)
    (d / "config.xml").write_text("<Config><ApiKey>pkey</ApiKey></Config>", encoding="utf-8")


def _configure(fake: FakeProwlarr, tmp_path: Path, **kwargs: Any) -> tuple[str, str]:
    _write_xml(tmp_path)
    console = _console()
    defaults: dict[str, Any] = {"arr_api_keys": {}}
    key = configure_prowlarr(
        **(defaults | kwargs),
        console=console,
        config_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(fake)),
        skip_wait=True,
    )
    return key, console.export_text()


def test_removed_apps_are_deleted_and_unknown_ids_ignored(tmp_path: Path) -> None:
    fake = FakeProwlarr(
        {
            ("GET", "applications"): [
                {"id": 1, "implementation": "Radarr"},
                {"id": 2, "implementation": "Sonarr"},
            ]
        }
    )
    key, out = _configure(fake, tmp_path, removed_apps=["radarr", "bazarr"])
    assert key == "pkey"
    assert [(m, ep) for m, ep, _ in fake.writes] == [("DELETE", "applications/1")]
    assert "Prowlarr configured." in out


def test_apps_without_schema_or_key_are_skipped(tmp_path: Path) -> None:
    fake = FakeProwlarr()
    _, out = _configure(fake, tmp_path, arr_api_keys={"radarr": "rk", "sonarr": "", "bazarr": "bk"})
    assert "schema for Radarr not found" in out
    assert fake.writes == []


def test_existing_app_is_updated_with_internal_urls(tmp_path: Path) -> None:
    fake = FakeProwlarr(
        {
            ("GET", "applications"): [
                {
                    "id": 5,
                    "implementation": "Lidarr",
                    "fields": [
                        {"name": "prowlarrUrl"},
                        {"name": "baseUrl"},
                        {"name": "apiKey"},
                        {"name": "syncCategories", "value": [3000]},
                    ],
                }
            ]
        }
    )
    _, out = _configure(fake, tmp_path, arr_api_keys={"lidarr": "lk"})
    [payload] = fake.writes_to("PUT", "applications/5")
    assert payload["syncLevel"] == "fullSync"
    assert {f["name"]: f.get("value") for f in payload["fields"]} == {
        "prowlarrUrl": "http://prowlarr:9696",
        "baseUrl": "http://lidarr:8686",
        "apiKey": "lk",
        "syncCategories": [3000],
    }
    assert "synced: Lidarr" in out


def test_full_run_links_flaresolverr_adds_indexers_and_triggers_sync(tmp_path: Path) -> None:
    fake = FakeProwlarr(
        {
            ("GET", "applications/schema"): [{"implementation": "Radarr", "fields": []}],
            ("GET", "indexerproxy/schema"): [_PROXY_SCHEMA],
            ("GET", "indexer/schema"): [_NEWZNAB_SCHEMA],
            ("POST", "command"): httpx.Response(500),  # sync failure is ignored
        }
    )
    _, out = _configure(
        fake,
        tmp_path,
        arr_api_keys={"radarr": "rk"},
        indexers=[_spec()],
        flaresolverr_url="http://flaresolverr:8191",
    )
    assert fake.writes_to("POST", "command") == [{"name": "ApplicationIndexerSync"}]
    assert "synced: Radarr" in out
    assert "FlareSolverr proxy linked" in out
    assert "indexers: MyIndexer" in out


def test_admin_credentials_enable_forms_auth(tmp_path: Path) -> None:
    fake = FakeProwlarr({("GET", "config/host"): {"id": 1, "username": "", "password": ""}})
    _configure(fake, tmp_path, admin_creds=("admin", "pw"))
    [payload] = fake.writes_to("PUT", "config/host/1")
    assert payload == {"id": 1, "username": "admin", "password": "pw"}


def test_waits_for_config_and_ping_unless_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited: list[str] = []
    monkeypatch.setattr(prowlarr, "wait_for_file", lambda p, timeout: waited.append(str(p)))
    monkeypatch.setattr(prowlarr, "wait_for_http", lambda u, timeout: waited.append(u))
    _write_xml(tmp_path)
    fake = FakeProwlarr()
    configure_prowlarr(
        arr_api_keys={},
        console=Console(quiet=True),
        config_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(fake)),
    )
    assert waited == [str(tmp_path / "prowlarr" / "config.xml"), "http://127.0.0.1:9696/ping"]
