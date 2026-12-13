"""Property tests for qBittorrent credential helpers and log/conf utilities."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import subprocess
from pathlib import Path

import httpx
import pytest
from arr_installer.configurators import qbittorrent as qbt
from arr_installer.configurators.qbittorrent import (
    generate_qbittorrent_pbkdf2,
    update_qbittorrent_conf_credentials,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from rich.console import Console

from tests.fakes import FakeRunner

_PBKDF2_RE = re.compile(r'^"@ByteArray\(([A-Za-z0-9+/=]+):([A-Za-z0-9+/=]+)\)"$')
SALT = b"0123456789abcdef"


def _verify(entry: str, password: str) -> bool:
    match = _PBKDF2_RE.match(entry)
    assert match, entry
    salt, digest = (base64.b64decode(g) for g in match.groups())
    return hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 100_000) == digest


# ---------- generate_qbittorrent_pbkdf2


@settings(max_examples=15, deadline=None)  # 100k PBKDF2 iterations per example
@given(password=st.text(max_size=30), salt=st.binary(min_size=1, max_size=32))
def test_pbkdf2_entry_verifies_password(password: str, salt: bytes) -> None:
    entry = generate_qbittorrent_pbkdf2(password, salt=salt)
    assert _verify(entry, password)
    assert not _verify(entry, password + "x")


def test_pbkdf2_random_salt_differs() -> None:
    assert generate_qbittorrent_pbkdf2("pw") != generate_qbittorrent_pbkdf2("pw")


# ---------- update_qbittorrent_conf_credentials

_key = st.from_regex(r"[A-Za-z][A-Za-z0-9\\]{0,12}", fullmatch=True).filter(
    lambda k: "Username" not in k and "Password_PBKDF2" not in k
)
_value = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-.", max_size=10)
_section_name = st.sampled_from(["BitTorrent", "Core", "LegalNotice", "Meta", "Network"])
_section = st.tuples(_section_name, st.lists(st.tuples(_key, _value), max_size=4))
_username = st.from_regex(r"[A-Za-z0-9_.-]{1,16}", fullmatch=True)


def _render(sections: list[tuple[str, list[tuple[str, str]]]]) -> str:
    out: list[str] = []
    for name, items in sections:
        out.append(f"[{name}]")
        out.extend(f"{k}={v}" for k, v in items)
        out.append("")
    return "\n".join(out)


def _section_lines(conf: str, header: str) -> list[str]:
    lines, inside = [], False
    for line in conf.splitlines():
        if line.startswith("[") and line.endswith("]"):
            inside = line == header
            continue
        if inside:
            lines.append(line)
    return lines


@given(
    sections=st.lists(_section, max_size=4),
    target=st.sampled_from(["[WebUI]", "[Preferences]", None]),
    existing_creds=st.booleans(),
    username=_username,
)
@settings(deadline=None, max_examples=30)
def test_conf_update_places_exactly_one_credential_pair(
    sections: list[tuple[str, list[tuple[str, str]]]],
    target: str | None,
    existing_creds: bool,
    username: str,
) -> None:
    conf = _render(sections)
    if target == "[WebUI]":
        prefix = ""
        body = "Port=8081\n" + (
            "Username=~stale~\nPassword_PBKDF2=~stale~\n" if existing_creds else ""
        )
        conf += f"[WebUI]\n{body}"
    elif target == "[Preferences]":
        prefix = "WebUI\\"
        body = "WebUI\\Port=8081\n" + (
            "WebUI\\Username=~stale~\nWebUI\\Password_PBKDF2=~stale~\n" if existing_creds else ""
        )
        conf = f"[Preferences]\n{body}\n" + conf
    else:
        prefix = "WebUI\\"
    header = target or "[Preferences]"

    updated = update_qbittorrent_conf_credentials(conf, username, "pw", salt=SALT)
    section = _section_lines(updated, header)
    assert section.count(f"{prefix}Username={username}") == 1
    pw_lines = [ln for ln in section if ln.startswith(f"{prefix}Password_PBKDF2=")]
    assert len(pw_lines) == 1
    assert _verify(pw_lines[0].split("=", 1)[1], "pw")
    assert "~stale~" not in updated  # "~" is outside every generated alphabet
    # Idempotent for a fixed salt.
    assert update_qbittorrent_conf_credentials(updated, username, "pw", salt=SALT) == updated
    # Unrelated settings are preserved in order.
    for name, items in sections:
        if f"[{name}]" == header:
            continue
        for k, v in items:
            assert f"{k}={v}" in updated.splitlines()


def test_conf_update_on_empty_file() -> None:
    updated = update_qbittorrent_conf_credentials("", "admin", "pw", salt=SALT)
    lines = updated.splitlines()
    assert lines[0] == "[Preferences]"
    assert lines[1] == "WebUI\\Username=admin"


# ---------- _extract_temp_password_from_logs


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, fake_runner: FakeRunner) -> FakeRunner:
    monkeypatch.setattr(qbt, "run_cmd", fake_runner)
    return fake_runner


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]
    monkeypatch.setattr(qbt.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(qbt.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_extract_temp_password_uses_latest_match(runner: FakeRunner, clock: list[float]) -> None:
    logs = (
        "The WebUI administrator username is: admin\n"
        "A temporary password is provided for this session: first\n"
        "...restart...\n"
    )
    runner.on(
        "docker", "logs", stdout=logs, stderr="temporary password is provided for this session: Zx9"
    )
    assert qbt._extract_temp_password_from_logs() == "Zx9"


def test_extract_temp_password_times_out(runner: FakeRunner, clock: list[float]) -> None:
    runner.on("docker", "logs", stdout="starting...")
    assert qbt._extract_temp_password_from_logs(timeout=3) is None
    assert len(runner.calls) == 2


@given(password=st.from_regex(r"[A-Za-z0-9]{6,16}", fullmatch=True))
def test_temp_password_regex_round_trip(password: str) -> None:
    line = f"A temporary password is provided for this session: {password}"
    assert qbt._TEMP_PASS_RE.findall(line) == [password]


# ---------- _reset_credentials_via_conf


def test_reset_credentials_missing_conf(runner: FakeRunner, tmp_path: Path) -> None:
    assert not qbt._reset_credentials_via_conf(
        "admin",
        "pw",
        config_dir=tmp_path,
        compose_file=tmp_path / "dc.yml",
        base_url="http://127.0.0.1:8081",
        console=Console(quiet=True),
    )
    assert runner.calls == []


def test_reset_credentials_rewrites_conf_and_restarts(
    runner: FakeRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "qbittorrent" / "qBittorrent" / "qBittorrent.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("[Preferences]\nWebUI\\Username=old\n")
    waited: list[str] = []
    monkeypatch.setattr(qbt, "wait_for_http", lambda url, timeout: waited.append(url))

    def deny(*args: object) -> None:
        raise PermissionError

    monkeypatch.setattr(qbt.os, "chown", deny)
    compose = tmp_path / "dc.yml"
    assert qbt._reset_credentials_via_conf(
        "boss",
        "pw",
        config_dir=tmp_path,
        compose_file=compose,
        base_url="http://127.0.0.1:8081",
        console=Console(quiet=True),
    )
    assert "WebUI\\Username=boss" in conf.read_text()
    assert [c[-1] for c in runner.calls] == ["qbittorrent", "qbittorrent"]
    assert [c[-2] for c in runner.calls] == ["stop", "start"]
    assert waited == ["http://127.0.0.1:8081/"]


def test_reset_credentials_start_failure_propagates(
    runner: FakeRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "qbittorrent" / "qBittorrent" / "qBittorrent.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("")
    monkeypatch.setattr(qbt.os, "chown", lambda *a: None)
    runner.on(
        "docker",
        "compose",
        "-f",
        str(tmp_path / "dc.yml"),
        "start",
        raises=subprocess.CalledProcessError(1, "docker"),
    )
    with pytest.raises(subprocess.CalledProcessError):
        qbt._reset_credentials_via_conf(
            "boss",
            "pw",
            config_dir=tmp_path,
            compose_file=tmp_path / "dc.yml",
            base_url="http://x",
            console=Console(quiet=True),
        )
    assert os.path.exists(conf)


# ---------- stop_all_torrents


def _qbt_client(*, login_ok: set[str], has_stop: bool = True) -> tuple[httpx.Client, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/auth/login"):
            form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
            seen.append(f"login:{form['password']}")
            return httpx.Response(200, text="Ok." if form["password"] in login_ok else "Fails.")
        seen.append(path)
        if path.endswith("/torrents/stop") and not has_stop:
            return httpx.Response(404)
        assert request.content == b"hashes=all"
        return httpx.Response(200)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_stop_all_torrents_tries_passwords_in_order() -> None:
    client, seen = _qbt_client(login_ok={"old"})
    qbt.stop_all_torrents("admin", ["", "new", "old", "old"], client=client)
    assert seen == ["login:new", "login:old", "/api/v2/torrents/stop"]


def test_stop_all_torrents_falls_back_to_pause_on_qbittorrent_4() -> None:
    client, seen = _qbt_client(login_ok={"pw"}, has_stop=False)
    qbt.stop_all_torrents("admin", ["pw"], client=client)
    assert seen[-2:] == ["/api/v2/torrents/stop", "/api/v2/torrents/pause"]


def test_stop_all_torrents_raises_when_login_fails() -> None:
    client, _ = _qbt_client(login_ok=set())
    with pytest.raises(RuntimeError, match="Could not log in"):
        qbt.stop_all_torrents("admin", ["wrong"], client=client)


def test_stop_all_torrents_raises_when_unreachable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.Client(transport=httpx.MockTransport(refuse))
    with pytest.raises(RuntimeError, match="Could not reach qBittorrent"):
        qbt.stop_all_torrents("admin", ["pw"], client=client)
