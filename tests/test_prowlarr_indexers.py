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


# ---------------------------------------------------------------- helpers and edge cases


def test_category_groups_skip_malformed_ids() -> None:
    schema = {
        "capabilities": {
            "categories": [{"id": "abc"}, {"id": None}, {"id": 2010, "subCategories": None}]
        }
    }
    assert pi._category_groups(schema) == {2000}
    assert pi._category_groups({}) == set()


def test_choice_label_truncates_long_error_messages() -> None:
    cand = pi.IndexerCandidate("X", "x", {}, test_ok=False, test_message="word\n" * 40)
    label = pi.choice_label(cand, width=3)
    prefix = "✗ X    "  # name padded to width 3, then two spaces
    assert label.startswith(prefix) and label.endswith("…")
    assert len(label) == len(prefix) + 70
    assert "\n" not in label


def _candidate(name: str = "Alpha", **kwargs: Any) -> pi.IndexerCandidate:
    return pi.IndexerCandidate(name, name.lower(), {"name": name}, **kwargs)


def _api_from(handler: Any) -> ArrApiClient:
    return ArrApiClient(
        "http://p",
        "k",
        api_version="v1",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (httpx.ReadTimeout("slow"), "timed out"),
        (httpx.ConnectError("refused"), "refused"),
        (httpx.ConnectError(""), "ConnectError"),
    ],
)
def test_check_indexer_records_transport_failures(error: Exception, message: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    cand = _candidate()
    pi.check_indexer(_api_from(handler), cand)
    assert cand.test_ok is False and cand.test_message == message


def test_check_candidates_skips_when_everything_is_added() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no test expected")

    pi.check_candidates(_api_from(handler), [_candidate(existing_id=1)], Console(quiet=True))


# ---------------------------------------------------------------- apply_selection


class Recorder:
    """Answers writes from a {(method, target): status | exception} table (default 200)."""

    def __init__(self, replies: dict[tuple[str, str], int | Exception]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/")
        query = request.url.query.decode()
        target = f"{path}?{query}" if query else path
        self.calls.append((request.method, target))
        reply = self.replies.get((request.method, target), 200)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply, json=[{"errorMessage": f"status {reply}"}])


def _apply(
    recorder: Recorder, candidates: list[pi.IndexerCandidate], selected: set[str]
) -> tuple[list[str], list[str], str]:
    console = Console(record=True, width=200)
    added, removed = pi.apply_selection(
        _api_from(recorder), candidates, selected, console, confirm=lambda _m: True
    )
    return added, removed, console.export_text()


def test_passed_test_but_rejected_save_retries_with_force_save() -> None:
    rec = Recorder({("POST", "indexer"): 400})
    added, _, _ = _apply(rec, [_candidate(test_ok=True)], {"alpha"})
    assert added == ["Alpha"]
    assert rec.calls == [("POST", "indexer"), ("POST", "indexer?forceSave=true")]


@pytest.mark.parametrize(
    ("replies", "test_ok", "expected"),
    [
        # Server error on a plain save is not retried
        ({("POST", "indexer"): 500}, True, "status 500"),
        # A failed test goes straight to forceSave; its rejection is reported
        ({("POST", "indexer?forceSave=true"): 400}, False, "status 400"),
        # Network failure
        ({("POST", "indexer"): httpx.ConnectError("refused")}, True, "refused"),
    ],
)
def test_add_failures_are_reported_and_skipped(
    replies: dict[tuple[str, str], int | Exception], test_ok: bool, expected: str
) -> None:
    rec = Recorder(replies)
    added, _, out = _apply(rec, [_candidate(test_ok=test_ok)], {"alpha"})
    assert added == []
    assert f"Could not add Alpha: {expected}" in out


def test_removal_failure_is_reported_and_others_still_removed() -> None:
    rec = Recorder({("DELETE", "indexer/1"): 500})
    cands = [_candidate("Alpha", existing_id=1), _candidate("Bravo", existing_id=2)]
    _, removed, out = _apply(rec, cands, set())
    assert removed == ["Bravo"]
    assert "Could not remove Alpha" in out


# ---------------------------------------------------------------- setup_indexers outcomes


def test_no_matching_indexers_exits_cleanly() -> None:
    fake = FakeProwlarr(schemas=[_schema("Private", privacy="private")], existing=[])
    console = Console(record=True, width=200)
    assert pi.setup_indexers(_api(fake), console, checkbox=lambda _m, _c: []) == 0
    assert "No public en-US torrent indexers" in console.export_text()


def test_keeping_the_defaults_reports_no_changes(fake: FakeProwlarr) -> None:
    console = Console(record=True, width=200)
    code = pi.setup_indexers(_api(fake), console, checkbox=lambda _m, _c: ["charlie"])
    assert code == 0
    assert "No changes." in console.export_text()
    assert fake.posts("command") == []


def test_failed_app_sync_is_only_a_warning() -> None:
    class SyncFails(FakeProwlarr):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/command"):
                return httpx.Response(500)
            return super().__call__(request)

    fake = SyncFails(schemas=[_schema("Alpha")], existing=[])
    console = Console(record=True, width=200)
    code = pi.setup_indexers(_api(fake), console, checkbox=lambda _m, _c: ["alpha"])
    assert code == 0
    out = console.export_text()
    assert "Could not trigger the app sync" in out
    assert "Added: Alpha" in out


# ---------------------------------------------------------------- main


def _fake_setup(result: int | BaseException) -> Any:
    def setup(api: ArrApiClient, console: Console, **kwargs: Any) -> int:
        if isinstance(result, BaseException):
            raise result
        return result

    return setup


def test_main_with_explicit_api_key_skips_the_stack_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pi, "resolve_stack_dir", lambda: pytest.fail("stack dir was read"))
    monkeypatch.setattr(pi, "setup_indexers", _fake_setup(0))
    assert pi.main(["--api-key", "k"]) == 0


def test_main_without_stack_dir_uses_the_installed_one(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    xml = tmp_path / "config" / "prowlarr" / "config.xml"
    xml.parent.mkdir(parents=True)
    xml.write_text("<Config><ApiKey>k</ApiKey></Config>", encoding="utf-8")
    monkeypatch.setattr(pi, "resolve_stack_dir", lambda: tmp_path)
    monkeypatch.setattr(pi, "setup_indexers", _fake_setup(0))
    assert pi.main([]) == 0


def test_main_asks_for_sudo_on_permission_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def denied() -> Any:
        raise PermissionError("Permission denied: '/opt/arr-stack'")

    monkeypatch.setattr(pi, "resolve_stack_dir", denied)
    assert pi.main([]) == 1
    assert "Run it with sudo" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        (KeyboardInterrupt(), 130, "Cancelled by user"),
        (httpx.ConnectError("refused"), 1, "Prowlarr at http://127.0.0.1:9696 failed"),
    ],
)
def test_main_handles_interrupts_and_http_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    code: int,
    message: str,
) -> None:
    monkeypatch.setattr(pi, "setup_indexers", _fake_setup(error))
    assert pi.main(["--api-key", "k"]) == code
    assert message in capsys.readouterr().out
