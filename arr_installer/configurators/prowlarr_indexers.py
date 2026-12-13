"""Post-install: test public torrent indexers in Prowlarr and pick which to keep.

Lists every Prowlarr indexer definition that is a public torrent tracker in the
chosen language (default en-US) carrying both Movies and TV categories, tests the
connection of each one not yet added, then shows a checkbox list:

* indexers already in Prowlarr are pre-checked and not re-tested; unchecking one
  removes it (after a confirmation);
* indexers that passed the test are pre-checked;
* indexers that failed are unchecked and show the reason; checking one still adds
  it, saved with ``forceSave`` so Prowlarr accepts it despite the failed test.

Run after the installer, as root (the Prowlarr API key lives in a root-owned file):
``sudo <stack dir>/.venv/bin/arr-prowlarr-indexers`` or ``just prowlarr-indexers``.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import questionary
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn

from arr_installer.configurators.arr_common import ArrApiClient
from arr_installer.configurators.base import read_arr_api_key
from arr_installer.configurators.prowlarr import _extract_prowlarr_error
from arr_installer.paths import resolve_stack_dir, validate_stack_dir

MOVIES_CATEGORY = 2000
TV_CATEGORY = 5000
DEFAULT_PROWLARR_URL = "http://127.0.0.1:9696"
DEFAULT_LANGUAGE = "en-US"
DEFAULT_WORKERS = 8


@dataclass
class IndexerCandidate:
    """One Prowlarr indexer definition offered in the checkbox list."""

    name: str
    definition_name: str
    payload: dict[str, Any]
    existing_id: int | None = None
    test_ok: bool | None = None  # None: not tested (already added)
    test_message: str = ""

    @property
    def is_existing(self) -> bool:
        return self.existing_id is not None


def _category_groups(schema: dict[str, Any]) -> set[int]:
    """Top-level Newznab category groups (2000, 5000, ...) an indexer serves."""
    groups: set[int] = set()
    caps = schema.get("capabilities") or {}
    for cat in caps.get("categories") or []:
        for item in [cat, *(cat.get("subCategories") or [])]:
            try:
                groups.add(int(item.get("id", 0)) // 1000 * 1000)
            except (TypeError, ValueError):
                continue
    return groups


def matches_filter(schema: dict[str, Any], *, language: str = DEFAULT_LANGUAGE) -> bool:
    """True for a public torrent indexer in `language` that serves both Movies and TV."""
    if str(schema.get("protocol", "")).lower() != "torrent":
        return False
    if str(schema.get("privacy", "")).lower() != "public":
        return False
    if str(schema.get("language", "")).lower() != language.lower():
        return False
    groups = _category_groups(schema)
    return MOVIES_CATEGORY in groups and TV_CATEGORY in groups


def _definition_key(item: dict[str, Any]) -> str:
    return str(item.get("definitionName") or item.get("name") or "").lower()


def prepare_payload(
    schema: dict[str, Any],
    *,
    app_profile_id: int,
    flaresolverr_tag_id: int | None,
) -> dict[str, Any]:
    """Turn an indexer schema into a payload Prowlarr can test and save."""
    payload = dict(schema)
    payload["enable"] = True
    if not payload.get("appProfileId"):
        payload["appProfileId"] = app_profile_id

    fields = [dict(f) for f in payload.get("fields") or []]
    field_names = {str(f.get("name", "")) for f in fields}
    # Cloudflare-protected definitions carry an info_flaresolverr field; the tag routes them.
    if flaresolverr_tag_id is not None and "info_flaresolverr" in field_names:
        payload["tags"] = sorted({*(payload.get("tags") or []), flaresolverr_tag_id})

    default_urls = payload.get("indexerUrls") or []
    for item in fields:
        if item.get("name") == "baseUrl" and not item.get("value") and default_urls:
            item["value"] = default_urls[0]
    payload["fields"] = fields
    return payload


def build_candidates(
    schemas: list[dict[str, Any]],
    existing: list[dict[str, Any]],
    *,
    language: str = DEFAULT_LANGUAGE,
    app_profile_id: int = 1,
    flaresolverr_tag_id: int | None = None,
) -> list[IndexerCandidate]:
    """Filtered, name-sorted candidates, linked to indexers already in Prowlarr."""
    existing_by_key = {_definition_key(idx): idx for idx in existing}
    candidates: list[IndexerCandidate] = []
    for schema in schemas:
        if not matches_filter(schema, language=language):
            continue
        key = _definition_key(schema)
        current = existing_by_key.get(key)
        candidates.append(
            IndexerCandidate(
                name=str(current.get("name") if current else schema.get("name")),
                definition_name=key,
                payload=prepare_payload(
                    schema,
                    app_profile_id=app_profile_id,
                    flaresolverr_tag_id=flaresolverr_tag_id,
                ),
                existing_id=int(current["id"]) if current else None,
            )
        )
    candidates.sort(key=lambda c: c.name.lower())
    return candidates


def check_indexer(api: ArrApiClient, candidate: IndexerCandidate) -> None:
    """Run Prowlarr's connection test for one candidate and record the outcome."""
    try:
        api.post("indexer/test", candidate.payload)
    except httpx.HTTPStatusError as exc:
        candidate.test_ok = False
        candidate.test_message = _extract_prowlarr_error(exc.response)
    except httpx.TimeoutException:
        candidate.test_ok = False
        candidate.test_message = "timed out"
    except httpx.HTTPError as exc:
        candidate.test_ok = False
        candidate.test_message = str(exc) or type(exc).__name__
    else:
        candidate.test_ok = True
        candidate.test_message = "OK"


def check_candidates(
    api: ArrApiClient,
    candidates: list[IndexerCandidate],
    console: Console,
    *,
    workers: int = DEFAULT_WORKERS,
) -> None:
    """Test every candidate not yet in Prowlarr, several at a time."""
    pending = [c for c in candidates if not c.is_existing]
    if not pending:
        return
    with (
        Progress(
            TextColumn("Testing indexers"),
            BarColumn(),
            MofNCompleteColumn(),
            TextColumn("{task.description}"),
            console=console,
            transient=True,
        ) as progress,
        ThreadPoolExecutor(max_workers=max(1, workers)) as pool,
    ):
        task = progress.add_task("", total=len(pending))
        futures = {pool.submit(check_indexer, api, c): c for c in pending}
        for future in as_completed(futures):
            future.result()
            progress.update(task, advance=1, description=futures[future].name)


def _truncate(text: str, limit: int = 70) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def choice_label(candidate: IndexerCandidate, width: int) -> str:
    name = candidate.name.ljust(width)
    if candidate.is_existing:
        return f"• {name}  already added"
    if candidate.test_ok:
        return f"✓ {name}  test passed"
    return f"✗ {name}  {_truncate(candidate.test_message)}"


def default_checked(candidate: IndexerCandidate) -> bool:
    return candidate.is_existing or bool(candidate.test_ok)


CheckboxPrompt = Callable[[str, list[questionary.Choice]], "list[str] | None"]
ConfirmPrompt = Callable[[str], "bool | None"]


def _ask_checkbox(message: str, choices: list[questionary.Choice]) -> list[str] | None:
    return questionary.checkbox(
        message,
        choices=choices,
        instruction="(space: toggle, a: toggle all, i: invert, enter: apply)",
    ).ask()


def _ask_confirm(message: str) -> bool | None:
    return questionary.confirm(message, default=False).ask()


def apply_selection(
    api: ArrApiClient,
    candidates: list[IndexerCandidate],
    selected: set[str],
    console: Console,
    *,
    confirm: ConfirmPrompt = _ask_confirm,
) -> tuple[list[str], list[str]]:
    """Add newly checked indexers, remove unchecked existing ones. Returns (added, removed)."""
    added: list[str] = []
    removed: list[str] = []

    for cand in candidates:
        if cand.is_existing or cand.definition_name not in selected:
            continue
        # A failed test would make a plain POST fail; forceSave keeps the user's choice.
        endpoint = "indexer" if cand.test_ok else "indexer?forceSave=true"
        try:
            try:
                api.post(endpoint, cand.payload)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 400 or endpoint.endswith("forceSave=true"):
                    raise
                # The test passed a moment ago; a flaky mirror can still reject the save.
                api.post("indexer?forceSave=true", cand.payload)
            added.append(cand.name)
        except httpx.HTTPStatusError as exc:
            console.print(
                f"[yellow]![/yellow] Could not add [bold]{cand.name}[/bold]: "
                f"{_extract_prowlarr_error(exc.response)}"
            )
        except httpx.HTTPError as exc:
            console.print(f"[yellow]![/yellow] Could not add [bold]{cand.name}[/bold]: {exc}")

    to_remove = [c for c in candidates if c.is_existing and c.definition_name not in selected]
    if to_remove:
        names = ", ".join(c.name for c in to_remove)
        if confirm(f"Remove {len(to_remove)} indexer(s) from Prowlarr: {names}?"):
            for cand in to_remove:
                try:
                    api.delete(f"indexer/{cand.existing_id}")
                    removed.append(cand.name)
                except httpx.HTTPError as exc:
                    console.print(
                        f"[yellow]![/yellow] Could not remove [bold]{cand.name}[/bold]: {exc}"
                    )
        else:
            console.print("[dim]Kept the unchecked indexers that were already added.[/dim]")

    return added, removed


def _flaresolverr_tag_id(api: ArrApiClient) -> int | None:
    """The tag the installer links to its FlareSolverr proxy, if it exists."""
    tags: list[dict[str, Any]] = api.get("tag")
    tag = next((t for t in tags if str(t.get("label", "")).lower() == "flaresolverr"), None)
    return int(tag["id"]) if tag else None


def setup_indexers(
    api: ArrApiClient,
    console: Console,
    *,
    language: str = DEFAULT_LANGUAGE,
    workers: int = DEFAULT_WORKERS,
    checkbox: CheckboxPrompt = _ask_checkbox,
    confirm: ConfirmPrompt = _ask_confirm,
) -> int:
    """Discover, test, prompt and apply. Returns a process exit code."""
    console.print("Loading indexer definitions from Prowlarr…")
    schemas: list[dict[str, Any]] = api.get("indexer/schema")
    existing: list[dict[str, Any]] = api.get("indexer")
    profiles: list[dict[str, Any]] = api.get("appprofile")
    candidates = build_candidates(
        schemas,
        existing,
        language=language,
        app_profile_id=int(profiles[0]["id"]) if profiles else 1,
        flaresolverr_tag_id=_flaresolverr_tag_id(api),
    )
    if not candidates:
        console.print(
            f"[yellow]No public {language} torrent indexers with Movies and TV categories "
            "were found.[/yellow]"
        )
        return 0

    new_count = sum(1 for c in candidates if not c.is_existing)
    console.print(
        f"Found [bold]{len(candidates)}[/bold] public {language} torrent indexers for Movies "
        f"and TV ({len(candidates) - new_count} already added). Testing {new_count}…"
    )
    check_candidates(api, candidates, console, workers=workers)
    passed = sum(1 for c in candidates if c.test_ok)
    failed = sum(1 for c in candidates if c.test_ok is False)
    console.print(f"Connection tests: [green]{passed} passed[/green], [red]{failed} failed[/red].")

    width = max(len(c.name) for c in candidates)
    choices = [
        questionary.Choice(
            title=choice_label(c, width), value=c.definition_name, checked=default_checked(c)
        )
        for c in candidates
    ]
    answer = checkbox("Select the indexers to keep in Prowlarr:", choices)
    if answer is None:
        console.print("[yellow]Cancelled; nothing changed.[/yellow]")
        return 130

    added, removed = apply_selection(api, candidates, set(answer), console, confirm=confirm)
    if added or removed:
        try:
            api.post("command", {"name": "ApplicationIndexerSync"})
        except httpx.HTTPError:
            console.print("[yellow]![/yellow] Could not trigger the app sync; Prowlarr will retry.")
    if added:
        console.print(f"[green]✓[/green] Added: {', '.join(added)}")
    if removed:
        console.print(f"[green]✓[/green] Removed: {', '.join(removed)}")
    if not added and not removed:
        console.print("No changes.")
    return 0


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="arr-prowlarr-indexers",
        description=(
            "Test Prowlarr's public torrent indexers for Movies and TV and choose which to add."
        ),
    )
    parser.add_argument(
        "--stack-dir",
        default=None,
        help="Stack directory holding config/prowlarr/config.xml (default: as the installer)",
    )
    parser.add_argument("--url", default=DEFAULT_PROWLARR_URL, help="Prowlarr base URL")
    parser.add_argument(
        "--api-key",
        default=None,
        help="Prowlarr API key (default: read from the stack's config.xml)",
    )
    parser.add_argument(
        "--language", default=DEFAULT_LANGUAGE, help="Indexer language (default: en-US)"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Indexers tested at once (default: {DEFAULT_WORKERS})",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    console = Console()

    api_key = args.api_key
    if not api_key:
        try:
            stack_dir = (
                validate_stack_dir(args.stack_dir, base=Path.cwd())
                if args.stack_dir
                else resolve_stack_dir()
            )
            api_key = read_arr_api_key(stack_dir / "config" / "prowlarr" / "config.xml")
        except PermissionError as exc:
            console.print(f"[bold red]Error:[/bold red] {exc}. Run it with sudo.")
            return 1
        except (OSError, ValueError) as exc:
            console.print(f"[bold red]Error:[/bold red] could not read the Prowlarr API key: {exc}")
            return 1

    try:
        with ArrApiClient(args.url, api_key, api_version="v1") as api:
            return setup_indexers(api, console, language=args.language, workers=args.workers)
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled by user.[/yellow]")
        return 130
    except httpx.HTTPError as exc:
        console.print(f"[bold red]Error:[/bold red] Prowlarr at {args.url} failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
