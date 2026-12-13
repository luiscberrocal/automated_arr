"""Ubuntu provisioning tests with subprocess and host lookups faked out."""

from __future__ import annotations

import ipaddress
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from arr_installer.system import snap_docker, ubuntu
from arr_installer.system.ubuntu import (
    detect_system_info,
    ensure_docker_installed,
    ensure_system_packages,
    is_docker_installed,
    lan_subnet_for_ip,
    run_cmd,
)
from hypothesis import given
from hypothesis import strategies as st
from rich.console import Console

from tests.fakes import FakeRunner

QUIET = Console(quiet=True)


# ---------- run_cmd


def test_run_cmd_merges_env_and_passes_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, "out", "")

    monkeypatch.setattr(ubuntu.subprocess, "run", fake_run)
    monkeypatch.setenv("KEEP_ME", "1")
    res = run_cmd(["echo"], check=False, capture=True, timeout=3, env={"EXTRA": "x"})
    assert res.stdout == "out"
    assert seen["cmd"] == ["echo"]
    assert seen["check"] is False and seen["capture_output"] is True and seen["timeout"] == 3
    assert seen["text"] is True
    assert seen["env"]["EXTRA"] == "x" and seen["env"]["KEEP_ME"] == "1"


# ---------- lan_subnet_for_ip


@given(addr=st.ip_addresses(v=4))
def test_lan_subnet_contains_ip_or_falls_back(addr: ipaddress.IPv4Address) -> None:
    subnet = lan_subnet_for_ip(str(addr))
    if addr.is_loopback:
        assert subnet == "192.168.0.0/16"
    else:
        net = ipaddress.ip_network(subnet)
        assert net.prefixlen == 24
        assert addr in net


@given(junk=st.text(max_size=20))
def test_lan_subnet_never_raises(junk: str) -> None:
    ipaddress.ip_network(lan_subnet_for_ip(junk))


@pytest.mark.parametrize(
    ("ip", "expected"),
    [
        ("192.168.1.100", "192.168.1.0/24"),
        ("10.0.5.7", "10.0.5.0/24"),
        ("127.0.0.1", "192.168.0.0/16"),
        ("not-an-ip", "192.168.0.0/16"),
        ("fe80::1", "192.168.0.0/16"),
    ],
)
def test_lan_subnet_examples(ip: str, expected: str) -> None:
    assert lan_subnet_for_ip(ip) == expected


# ---------- host detection


def test_read_os_release(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    os_release = tmp_path / "os-release"
    os_release.write_text(
        '# comment\nPRETTY_NAME="Ubuntu 26.04 LTS"\nVERSION_CODENAME=resolute\nBAD\n'
    )
    monkeypatch.setattr(ubuntu, "Path", lambda p: os_release if p == "/etc/os-release" else Path(p))
    assert ubuntu._read_os_release() == {
        "PRETTY_NAME": "Ubuntu 26.04 LTS",
        "VERSION_CODENAME": "resolute",
    }


def test_read_os_release_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ubuntu, "Path", lambda p: tmp_path / "nope")
    assert ubuntu._read_os_release() == {}


def test_detect_primary_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSock:
        def __enter__(self) -> FakeSock:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def connect(self, addr: tuple[str, int]) -> None:
            pass

        def getsockname(self) -> tuple[str, int]:
            return ("192.168.1.42", 5555)

    monkeypatch.setattr(ubuntu.socket, "socket", lambda *a: FakeSock())
    assert ubuntu._detect_primary_ip() == "192.168.1.42"

    def no_net(*a: object) -> FakeSock:
        raise OSError("network unreachable")

    monkeypatch.setattr(ubuntu.socket, "socket", no_net)
    assert ubuntu._detect_primary_ip() == "127.0.0.1"


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, fake_runner: FakeRunner) -> FakeRunner:
    monkeypatch.setattr(ubuntu, "run_cmd", fake_runner)
    return fake_runner


def _patch_tz_file(monkeypatch: pytest.MonkeyPatch, tz_file: Path) -> None:
    monkeypatch.setattr(ubuntu, "Path", lambda p: tz_file if p == "/etc/timezone" else Path(p))


def test_detect_timezone_from_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: FakeRunner
) -> None:
    tz = tmp_path / "timezone"
    tz.write_text("America/Panama\n")
    _patch_tz_file(monkeypatch, tz)
    assert ubuntu._detect_timezone() == "America/Panama"
    assert runner.calls == []


def test_detect_timezone_from_timedatectl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: FakeRunner
) -> None:
    tz = tmp_path / "timezone"
    tz.write_text("  \n")
    _patch_tz_file(monkeypatch, tz)
    runner.on("timedatectl", stdout="Europe/Madrid\n")
    assert ubuntu._detect_timezone() == "Europe/Madrid"


@pytest.mark.parametrize(
    "kwargs", [{"returncode": 1}, {"stdout": "  "}, {"raises": FileNotFoundError()}]
)
def test_detect_timezone_defaults_to_utc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: FakeRunner, kwargs: dict[str, Any]
) -> None:
    _patch_tz_file(monkeypatch, tmp_path / "missing")
    runner.on("timedatectl", **kwargs)
    assert ubuntu._detect_timezone() == "Etc/UTC"


def test_get_group_gid(monkeypatch: pytest.MonkeyPatch) -> None:
    groups = {"docker": 998}

    def getgrnam(name: str) -> SimpleNamespace:
        return SimpleNamespace(gr_gid=groups[name])

    monkeypatch.setattr(ubuntu.grp, "getgrnam", getgrnam)
    assert ubuntu.get_docker_gid() == 998
    assert ubuntu._get_group_gid("render") is None


@pytest.fixture
def fake_host(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    host: dict[str, Any] = {
        "users": {"alice": (1001, 1001), "root": (0, 0)},
        "uid1000": ("ubuntu", 1000, 1000),
        "dri": True,
        "groups": {"render": 109, "video": 44, "docker": 998},
    }

    def getpwnam(name: str) -> SimpleNamespace:
        uid, gid = host["users"][name]
        return SimpleNamespace(pw_uid=uid, pw_gid=gid, pw_name=name)

    def getpwuid(uid: int) -> SimpleNamespace:
        if host["uid1000"] is None:
            raise KeyError(uid)
        name, u, g = host["uid1000"]
        return SimpleNamespace(pw_name=name, pw_uid=u, pw_gid=g)

    def getgrnam(name: str) -> SimpleNamespace:
        return SimpleNamespace(gr_gid=host["groups"][name])

    class FakePath:
        def __init__(self, p: str) -> None:
            self.p = p

        def exists(self) -> bool:
            return host["dri"] and self.p.startswith("/dev/dri/")

    monkeypatch.setattr(ubuntu.pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(ubuntu.pwd, "getpwuid", getpwuid)
    monkeypatch.setattr(ubuntu.grp, "getgrnam", getgrnam)
    monkeypatch.setattr(ubuntu, "Path", FakePath)
    monkeypatch.setattr(
        ubuntu, "_read_os_release", lambda: {"PRETTY_NAME": "Ubuntu 26.04", "VERSION_CODENAME": "x"}
    )
    monkeypatch.setattr(ubuntu, "_detect_timezone", lambda: "America/Panama")
    monkeypatch.setattr(ubuntu, "_detect_primary_ip", lambda: "192.168.1.5")
    monkeypatch.setattr(ubuntu.socket, "gethostname", lambda: "arrbox")
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.delenv("USER", raising=False)
    return host


def test_detect_system_info_sudo_user(
    fake_host: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUDO_USER", "alice")
    info = detect_system_info()
    assert (info.default_user, info.default_uid, info.default_gid) == ("alice", 1001, 1001)
    assert info.has_dri and info.render_gid == 109 and info.video_gid == 44
    assert info.docker_gid == 998
    assert info.os_pretty_name == "Ubuntu 26.04" and info.codename == "x"
    assert info.primary_ip == "192.168.1.5" and info.hostname == "arrbox"


@pytest.mark.parametrize(
    ("os_rel", "expected"),
    [
        # Pop!_OS 24.04
        ({"ID": "pop", "VERSION_CODENAME": "noble", "UBUNTU_CODENAME": "noble"}, "noble"),
        # Linux Mint names its releases itself; Docker's repo only knows the Ubuntu base.
        ({"ID": "linuxmint", "VERSION_CODENAME": "wilma", "UBUNTU_CODENAME": "noble"}, "noble"),
        ({"ID": "ubuntu", "VERSION_CODENAME": "resolute"}, "resolute"),
        ({"ID": "ubuntu", "VERSION_CODENAME": "x", "UBUNTU_CODENAME": ""}, "x"),
        ({}, "resolute"),
    ],
)
def test_ubuntu_codename(os_rel: dict[str, str], expected: str) -> None:
    assert ubuntu._ubuntu_codename(os_rel) == expected


def test_detect_system_info_root_prefers_uid_1000(fake_host: dict[str, Any]) -> None:
    fake_host["dri"] = False
    info = detect_system_info()  # no SUDO_USER/USER -> "root"
    assert (info.default_user, info.default_uid) == ("ubuntu", 1000)
    assert not info.has_dri and info.render_gid is None and info.video_gid is None


def test_detect_system_info_root_without_uid_1000(fake_host: dict[str, Any]) -> None:
    fake_host["uid1000"] = None
    info = detect_system_info()
    assert (info.default_user, info.default_uid, info.default_gid) == ("root", 1000, 1000)


def test_detect_system_info_unknown_user(
    fake_host: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("USER", "ghost")
    info = detect_system_info()
    assert (info.default_user, info.default_uid) == ("ghost", 1000)


# ---------- packages & docker


def test_system_packages_already_installed(runner: FakeRunner) -> None:
    ensure_system_packages(QUIET)
    assert runner.commands("apt-get") == []
    assert len(runner.commands("dpkg")) == 8


def test_system_packages_installs_missing(runner: FakeRunner) -> None:
    runner.on("dpkg", "-s", "rsync", returncode=1)
    runner.on("dpkg", "-s", "acl", returncode=1)
    ensure_system_packages(QUIET)
    apt = runner.commands("apt-get")
    assert apt == [
        ["apt-get", "update", "-qq"],
        ["apt-get", "install", "-y", "-qq", "rsync", "acl"],
    ]
    install_kwargs = runner.kwargs[runner.calls.index(apt[1])]
    assert install_kwargs["env"] == {"DEBIAN_FRONTEND": "noninteractive"}


def test_system_packages_dry_run(runner: FakeRunner) -> None:
    runner.on("dpkg", returncode=1)
    ensure_system_packages(QUIET, dry_run=True)
    assert runner.commands("apt-get") == []


def test_is_docker_installed(monkeypatch: pytest.MonkeyPatch, runner: FakeRunner) -> None:
    monkeypatch.setattr(ubuntu.shutil, "which", lambda name: None)
    assert not is_docker_installed()
    assert runner.calls == []
    monkeypatch.setattr(ubuntu.shutil, "which", lambda name: "/usr/bin/docker")
    assert is_docker_installed()
    runner.on("docker", "compose", returncode=1)
    assert not is_docker_installed()


def test_docker_install_keeps_snap_docker(
    monkeypatch: pytest.MonkeyPatch, docker_env: FakeRunner
) -> None:
    monkeypatch.setattr(snap_docker, "snap_docker_path", lambda: "/snap/bin/docker")
    monkeypatch.setattr(ubuntu, "_try_install_official_docker", _fail_if_called)
    ensure_docker_installed(QUIET, username="alice")
    assert docker_env.calls == [
        ["systemctl", "enable", "--now", "snap.docker.dockerd.service"],
        ["usermod", "-aG", "docker", "alice"],
    ]
    assert docker_env.commands("apt-get") == []


def _fail_if_called(*args: Any, **kwargs: Any) -> bool:
    raise AssertionError("must not install Docker over the snap")


@pytest.fixture
def docker_env(monkeypatch: pytest.MonkeyPatch, runner: FakeRunner) -> FakeRunner:
    monkeypatch.setattr(
        ubuntu.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=1000, pw_gid=1000)
    )
    return runner


def test_docker_already_installed_adds_user_to_group(
    monkeypatch: pytest.MonkeyPatch, docker_env: FakeRunner
) -> None:
    monkeypatch.setattr(ubuntu, "is_docker_installed", lambda: True)
    ensure_docker_installed(QUIET, username="alice")
    assert docker_env.calls == [
        ["systemctl", "enable", "--now", "docker.service"],
        ["usermod", "-aG", "docker", "alice"],
    ]


def test_docker_group_skips_root_and_unknown_users(
    monkeypatch: pytest.MonkeyPatch, docker_env: FakeRunner
) -> None:
    monkeypatch.setattr(ubuntu, "is_docker_installed", lambda: True)
    ensure_docker_installed(QUIET, username="root")
    assert docker_env.commands("usermod") == []

    def missing(name: str) -> SimpleNamespace:
        raise KeyError(name)

    monkeypatch.setattr(ubuntu.pwd, "getpwnam", missing)
    ensure_docker_installed(QUIET, username="ghost")
    assert docker_env.commands("usermod") == []


def test_docker_install_dry_run(monkeypatch: pytest.MonkeyPatch, docker_env: FakeRunner) -> None:
    monkeypatch.setattr(ubuntu, "is_docker_installed", lambda: False)
    ensure_docker_installed(QUIET, dry_run=True)
    assert docker_env.calls == []


def test_docker_install_falls_back_to_ubuntu_packages(
    monkeypatch: pytest.MonkeyPatch, docker_env: FakeRunner
) -> None:
    monkeypatch.setattr(ubuntu, "is_docker_installed", lambda: False)
    monkeypatch.setattr(ubuntu, "_try_install_official_docker", lambda codename, env: False)
    ensure_docker_installed(QUIET, codename="resolute")
    assert ["apt-get", "install", "-y", "-qq", "docker.io", "docker-compose-v2"] in docker_env.calls


def test_docker_install_official_repo(
    monkeypatch: pytest.MonkeyPatch, docker_env: FakeRunner
) -> None:
    monkeypatch.setattr(ubuntu, "is_docker_installed", lambda: False)
    monkeypatch.setattr(ubuntu, "_try_install_official_docker", lambda codename, env: True)
    ensure_docker_installed(QUIET)
    assert not any("docker.io" in c for c in docker_env.calls)


@pytest.fixture
def apt_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    def fake_path(p: str) -> Path:
        return tmp_path / p.lstrip("/")

    (tmp_path / "etc" / "apt" / "sources.list.d").mkdir(parents=True)
    monkeypatch.setattr(ubuntu, "Path", fake_path)
    return tmp_path


def test_try_install_official_docker(runner: FakeRunner, apt_paths: Path) -> None:
    def fake_curl(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_text("GPG KEY")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    runner.rules.insert(0, (("curl", "-fsSL"), fake_curl))
    runner.on("dpkg", "--print-architecture", stdout="amd64\n")
    assert ubuntu._try_install_official_docker("resolute", {"DEBIAN_FRONTEND": "noninteractive"})

    sources = (apt_paths / "etc/apt/sources.list.d/docker.sources").read_text()
    assert "Suites: resolute\n" in sources
    assert "Architectures: amd64\n" in sources
    assert f"Signed-By: {apt_paths / 'etc/apt/keyrings/docker.asc'}" in sources
    assert any("docker-ce" in c for c in runner.calls)


def test_try_install_official_docker_unsupported_codename(
    runner: FakeRunner, apt_paths: Path
) -> None:
    runner.on("curl", "-fsSI", returncode=22)
    assert not ubuntu._try_install_official_docker("future", {})
    assert len(runner.calls) == 1


def test_try_install_official_docker_failure_mid_way(runner: FakeRunner, apt_paths: Path) -> None:
    runner.on("curl", "-fsSL", raises=subprocess.CalledProcessError(22, "curl"))
    assert not ubuntu._try_install_official_docker("resolute", {})
