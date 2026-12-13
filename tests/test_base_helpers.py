"""Tests for configurator base helpers: readiness polling and API key discovery."""

from __future__ import annotations

import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest
from arr_installer.configurators import base
from arr_installer.configurators.base import (
    read_arr_api_key,
    read_sabnzbd_api_key,
    wait_for_file,
    wait_for_http,
)
from hypothesis import given
from hypothesis import strategies as st


class FakeClock:
    """Deterministic replacement for time.monotonic/time.sleep."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr(base.time, "monotonic", c.monotonic)
    monkeypatch.setattr(base.time, "sleep", c.sleep)
    return c


# ---------- wait_for_file


def test_wait_for_file_returns_immediately(tmp_path: Path, clock: FakeClock) -> None:
    f = tmp_path / "config.xml"
    f.write_text("<Config/>")
    assert wait_for_file(f) == f
    assert clock.sleeps == []


def test_wait_for_file_waits_for_non_empty(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "config.xml"
    f.touch()

    def sleep_then_write(seconds: float) -> None:
        clock.now += seconds
        f.write_text("<Config/>")

    monkeypatch.setattr(base.time, "sleep", sleep_then_write)
    assert wait_for_file(f, timeout=10, interval=2) == f


def test_wait_for_file_times_out(tmp_path: Path, clock: FakeClock) -> None:
    with pytest.raises(TimeoutError, match="config.xml"):
        wait_for_file(tmp_path / "config.xml", timeout=3, interval=1)
    assert clock.sleeps == [1, 1, 1]


# ---------- wait_for_http


@pytest.fixture
def http_responses(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Response | Exception]:
    script: list[httpx.Response | Exception] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def make_client(**kwargs: object) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(base.httpx, "Client", make_client)
    return script


def test_wait_for_http_succeeds_after_errors(
    clock: FakeClock, http_responses: list[httpx.Response | Exception]
) -> None:
    http_responses.extend([httpx.ConnectError("refused"), httpx.Response(503), httpx.Response(401)])
    wait_for_http("http://127.0.0.1:7878/ping", interval=1)
    assert clock.sleeps == [1, 1]


def test_wait_for_http_times_out_with_last_error(
    clock: FakeClock, http_responses: list[httpx.Response | Exception]
) -> None:
    http_responses.extend([httpx.Response(502)] * 5)
    with pytest.raises(TimeoutError, match="HTTP 502"):
        wait_for_http("http://x/ping", timeout=3, interval=1)


# ---------- API key readers

# Radarr writes config.xml itself, so only XML-legal characters are realistic
# (U+FFFE/U+FFFF are XML-illegal noncharacters).
_api_key = st.text(
    alphabet=st.characters(
        codec="utf-8",
        exclude_categories=("Cs", "Cc", "Zs", "Zl", "Zp"),
        exclude_characters="\ufffe\uffff",
    ),
    min_size=1,
    max_size=40,
)


@given(key=_api_key, pad=st.sampled_from(["", " ", "\n  "]))
def test_read_arr_api_key_round_trip(key: str, pad: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        xml = Path(tmp) / "config.xml"
        xml.write_text(
            f"<Config><Port>7878</Port><ApiKey>{pad}{escape(key)}{pad}</ApiKey></Config>",
            encoding="utf-8",
        )
        assert read_arr_api_key(xml) == key


@pytest.mark.parametrize(
    "body",
    ["<Config/>", "<Config><ApiKey></ApiKey></Config>", "<Config><ApiKey>  </ApiKey></Config>"],
)
def test_read_arr_api_key_missing(tmp_path: Path, body: str) -> None:
    xml = tmp_path / "config.xml"
    xml.write_text(body)
    with pytest.raises(ValueError, match="ApiKey"):
        read_arr_api_key(xml)


_ini_key = st.from_regex(r"[A-Za-z0-9]{1,40}", fullmatch=True)


@given(key=_ini_key, header=st.booleans(), extra_sections=st.booleans())
def test_read_sabnzbd_api_key_round_trip(key: str, header: bool, extra_sections: bool) -> None:
    lines = []
    if header:
        lines.append("__version__ = 19")
        lines.append("__encoding__ = utf-8")
    if extra_sections:
        lines += ["[servers]", "[[news.example.com]]", "host = news.example.com"]
    lines += ["[misc]", "host = 0.0.0.0", f"api_key = {key}"]
    with tempfile.TemporaryDirectory() as tmp:
        ini = Path(tmp) / "sabnzbd.ini"
        ini.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert read_sabnzbd_api_key(ini) == key


def test_read_sabnzbd_api_key_missing(tmp_path: Path) -> None:
    ini = tmp_path / "sabnzbd.ini"
    ini.write_text("[misc]\napi_key = \n")
    with pytest.raises(ValueError, match="api_key"):
        read_sabnzbd_api_key(ini)


def test_read_sabnzbd_api_key_no_sections(tmp_path: Path) -> None:
    ini = tmp_path / "sabnzbd.ini"
    ini.write_text("")
    with pytest.raises(ValueError):
        read_sabnzbd_api_key(ini)
