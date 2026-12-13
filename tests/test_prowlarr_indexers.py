"""Tests for the post-install Prowlarr indexer picker."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from arr_installer.configurators import prowlarr_indexers as pi
from arr_installer.configurators.arr_common import ArrApiClient
from rich.console import Console


def _schema(
    name: str,
    *,
    protocol: str = "torrent",
    privacy: str = "public",
    language: str = "en-US",
    categories: tuple[int, ...] = (2000, 5000),
    flaresolverr: bool = False,
) -> dict[str, Any]:
    fields: list[dict[str, Any]] = [{"name": "baseUrl", "value": None}]
    if flaresolverr:
        fields.append({"name": "info_flaresolverr", "value": None})
    return {
        "name": name,
        "definitionName": name.lower(),
        "implementation": "Cardigann",
        "protocol": protocol,
        "privacy": privacy,
        "language": language,
        "indexerUrls": [f"https://{name.lower()}.example/"],
        "capabilities": {
            "categories": [{"id": c, "name": str(c), "subCategories": []} for c in categories]
        },
        "fields": fields,
        "tags": [],
    }


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (_schema("Good"), True),
        (_schema("Usenet", protocol="usenet"), False),
        (_schema("Private", privacy="private"), False),
        (_schema("SemiPrivate", privacy="semiPrivate"), False),
        (_schema("French", language="fr-FR"), False),
        (_schema("MoviesOnly", categories=(2000,)), False),
        (_schema("TvOnly", categories=(5000,)), False),
    ],
)
def test_matches_filter(schema: dict[str, Any], expected: bool) -> None:
    assert pi.matches_filter(schema) is expected


def test_matches_filter_counts_subcategories() -> None:
    schema = _schema("Sub", categories=())
    schema["capabilities"]["categories"] = [
        {"id": 100001, "name": "custom", "subCategories": [{"id": 2040}, {"id": 5040}]}
    ]
    assert pi.matches_filter(schema)


def test_build_candidates_links_existing_and_prepares_payload() -> None:
    schemas = [
        _schema("Zeta"),
        _schema("Alpha", flaresolverr=True),
        _schema("Nope", privacy="private"),
    ]
    existing = [{"id": 7, "name": "Zeta (mine)", "definitionName": "zeta"}]

    cands = pi.build_candidates(schemas, existing, app_profile_id=3, flaresolverr_tag_id=9)

    assert [c.name for c in cands] == ["Alpha", "Zeta (mine)"]
    alpha, zeta = cands
    assert zeta.existing_id == 7 and alpha.existing_id is None
    assert alpha.payload["appProfileId"] == 3
    assert alpha.payload["tags"] == [9]
    assert {"name": "baseUrl", "value": "https://alpha.example/"} in alpha.payload["fields"]
    assert zeta.payload["tags"] == []  # no info_flaresolverr field, so no tag


class FakeProwlarr:
    """Minimal Prowlarr API: records calls, fails the test for names in `failing`."""

    def __init__(self, schemas: list[dict[str, Any]], existing: list[dict[str, Any]]):
        self.schemas = schemas
        self.existing = existing
        self.failing: set[str] = set()
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/")
        query = request.url.query.decode()
        target = f"{path}?{query}" if query else path
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, target, body))
        if request.method == "GET":
            data = {
                "indexer/schema": self.schemas,
                "indexer": self.existing,
                "appprofile": [{"id": 1}],
                "tag": [{"id": 4, "label": "flaresolverr"}],
            }[path]
            return httpx.Response(200, json=data)
        if path == "indexer/test":
            assert body is not None
            if body["name"] in self.failing:
                return httpx.Response(400, json=[{"errorMessage": "Unable to connect"}])
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"id": 1})

    def posts(self, target: str) -> list[dict[str, Any]]:
        return [b for m, t, b in self.calls if m == "POST" and t == target and b is not None]


@pytest.fixture
def fake() -> FakeProwlarr:
    return FakeProwlarr(
        schemas=[_schema("Alpha"), _schema("Bravo"), _schema("Charlie")],
        existing=[{"id": 11, "name": "Charlie", "definitionName": "charlie"}],
    )


def _api(fake: FakeProwlarr) -> ArrApiClient:
    return ArrApiClient(
        "http://prowlarr",
        "key",
        api_version="v1",
        client=httpx.Client(transport=httpx.MockTransport(fake)),
    )


def test_setup_indexers_tests_shows_and_applies(fake: FakeProwlarr) -> None:
    fake.failing = {"Bravo"}
    shown: list[Any] = []

    def checkbox(message: str, choices: list[Any]) -> list[str]:
        shown.extend(choices)
        # Keep the defaults, then also tick the failed Bravo and untick existing Charlie.
        return ["alpha", "bravo"]

    code = pi.setup_indexers(
        _api(fake), Console(quiet=True), workers=2, checkbox=checkbox, confirm=lambda _m: True
    )

    assert code == 0
    tested = {b["name"] for b in fake.posts("indexer/test")}
    assert tested == {"Alpha", "Bravo"}  # existing Charlie is not re-tested

    by_value = {c.value: c for c in shown}
    assert by_value["alpha"].checked and "test passed" in by_value["alpha"].title
    assert not by_value["bravo"].checked and "Unable to connect" in by_value["bravo"].title
    assert by_value["charlie"].checked and "already added" in by_value["charlie"].title

    assert [b["name"] for b in fake.posts("indexer")] == ["Alpha"]
    assert [b["name"] for b in fake.posts("indexer?forceSave=true")] == ["Bravo"]
    assert ("DELETE", "indexer/11", None) in fake.calls
    assert fake.posts("command") == [{"name": "ApplicationIndexerSync"}]


def test_declined_removal_keeps_existing(fake: FakeProwlarr) -> None:
    code = pi.setup_indexers(
        _api(fake),
        Console(quiet=True),
        checkbox=lambda _m, _c: [],
        confirm=lambda _m: False,
    )
    assert code == 0
    assert not any(m == "DELETE" for m, _, _ in fake.calls)
    assert fake.posts("command") == []


def test_cancelled_checkbox_changes_nothing(fake: FakeProwlarr) -> None:
    code = pi.setup_indexers(_api(fake), Console(quiet=True), checkbox=lambda _m, _c: None)
    assert code == 130
    assert not any(m in ("DELETE", "PUT") for m, _, _ in fake.calls)
    assert fake.posts("indexer") == []


def test_main_reads_api_key_from_stack_dir(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    xml = tmp_path / "config" / "prowlarr" / "config.xml"
    xml.parent.mkdir(parents=True)
    xml.write_text("<Config><ApiKey>abc123</ApiKey></Config>", encoding="utf-8")
    seen: dict[str, Any] = {}

    def fake_setup(api: ArrApiClient, console: Console, **kwargs: Any) -> int:
        seen["key"] = api._headers["X-Api-Key"]
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(pi, "setup_indexers", fake_setup)
    assert pi.main(["--stack-dir", str(tmp_path), "--workers", "3"]) == 0
    assert seen == {"key": "abc123", "language": "en-US", "workers": 3}


def test_main_reports_missing_config(tmp_path: Any) -> None:
    assert pi.main(["--stack-dir", str(tmp_path)]) == 1
