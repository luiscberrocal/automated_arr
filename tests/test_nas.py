"""NAS discovery, fstab management and mount orchestration tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from arr_installer.constants import FSTAB_BEGIN_MARKER, FSTAB_END_MARKER
from arr_installer.models import NasConfig
from arr_installer.system import nas as nas_mod
from arr_installer.system import snap_docker
from arr_installer.system.nas import (
    apply_nas_mount,
    build_fstab_entry,
    check_nas_reachable,
    configure_docker_mount_dependency,
    discover_nfs_shares,
    discover_smb_shares,
    is_mount_active,
    parse_showmount_output,
    parse_smbclient_output,
    unmount_nas,
    update_fstab_managed_block,
    write_smb_credentials,
)
from hypothesis import given
from hypothesis import strategies as st
from rich.console import Console

from tests.factories import NasConfigFactory
from tests.fakes import FakeRunner

QUIET = Console(quiet=True)

# ---------- strategies

# fstab-ish lines: no line-break characters, never equal to our markers.
_line = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs", "Zl", "Zp", "Cc")),
    max_size=40,
).filter(lambda s: s.strip() not in (FSTAB_BEGIN_MARKER, FSTAB_END_MARKER))
_fstab = st.lists(_line, max_size=10).map("\n".join)
_entry = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs", "Zl", "Zp", "Cc")),
    min_size=1,
    max_size=60,
).filter(lambda s: s.strip() not in (FSTAB_BEGIN_MARKER, FSTAB_END_MARKER))

_host = st.from_regex(r"[a-z0-9][a-z0-9.-]{0,20}", fullmatch=True)
_share_name = st.text(
    alphabet=st.characters(codec="ascii", categories=("L", "N"), include_characters="_-. "),
    min_size=1,
    max_size=15,
)


def _managed_block_count(text: str) -> int:
    return text.splitlines().count(FSTAB_BEGIN_MARKER)


# ---------- update_fstab_managed_block


def test_fstab_block_appended_after_existing_lines() -> None:
    out = update_fstab_managed_block("UUID=abc / ext4 defaults 0 1\n\n\n", "nas:/x /mnt nfs 0 0")
    assert out == (
        "UUID=abc / ext4 defaults 0 1\n\n"
        f"{FSTAB_BEGIN_MARKER}\nnas:/x /mnt nfs 0 0\n{FSTAB_END_MARKER}\n"
    )


def test_fstab_block_on_empty_file_has_no_leading_blank() -> None:
    out = update_fstab_managed_block("", "entry")
    assert out == f"{FSTAB_BEGIN_MARKER}\nentry\n{FSTAB_END_MARKER}\n"


@given(fstab=_fstab, entry=_entry)
def test_fstab_update_is_idempotent(fstab: str, entry: str) -> None:
    once = update_fstab_managed_block(fstab, entry)
    assert update_fstab_managed_block(once, entry) == once
    assert _managed_block_count(once) == 1


@given(fstab=_fstab, first=_entry, second=_entry)
def test_fstab_update_replaces_previous_entry(fstab: str, first: str, second: str) -> None:
    replaced = update_fstab_managed_block(update_fstab_managed_block(fstab, first), second)
    assert replaced == update_fstab_managed_block(fstab, second)


@given(fstab=_fstab, entry=_entry)
def test_fstab_removal_preserves_unmanaged_lines(fstab: str, entry: str) -> None:
    removed = update_fstab_managed_block(update_fstab_managed_block(fstab, entry), None)
    expected = fstab.splitlines()
    while expected and expected[-1] == "":
        expected.pop()
    assert removed == "\n".join(expected) + "\n"


def test_fstab_unterminated_managed_block_keeps_later_lines() -> None:
    fstab = f"{FSTAB_BEGIN_MARKER}\nold-entry\nUUID=root / ext4 defaults 0 1\n"
    out = update_fstab_managed_block(fstab, None)
    assert "UUID=root / ext4 defaults 0 1" in out


def test_fstab_unterminated_block_drops_only_stray_marker_and_appends_new_block() -> None:
    fstab = f"UUID=boot /boot vfat 0 2\n{FSTAB_BEGIN_MARKER}\nUUID=root / ext4 defaults 0 1\n"
    out = update_fstab_managed_block(fstab, "nas:/media /mnt/media nfs 0 0")
    assert out == (
        "UUID=boot /boot vfat 0 2\n"
        "UUID=root / ext4 defaults 0 1\n"
        "\n"
        f"{FSTAB_BEGIN_MARKER}\n"
        "nas:/media /mnt/media nfs 0 0\n"
        f"{FSTAB_END_MARKER}\n"
    )


def test_fstab_repeated_begin_keeps_lines_before_second_begin() -> None:
    fstab = (
        f"{FSTAB_BEGIN_MARKER}\nUUID=root / ext4 defaults 0 1\n"
        f"{FSTAB_BEGIN_MARKER}\nold-entry\n{FSTAB_END_MARKER}\n"
    )
    assert update_fstab_managed_block(fstab, None) == "UUID=root / ext4 defaults 0 1\n"


def test_fstab_terminated_block_is_still_removed() -> None:
    fstab = f"UUID=root / ext4 defaults 0 1\n{FSTAB_BEGIN_MARKER}\nold\n{FSTAB_END_MARKER}\n"
    assert update_fstab_managed_block(fstab, None) == "UUID=root / ext4 defaults 0 1\n"


# ---------- build_fstab_entry


def test_nfs_fstab_entry_escapes_spaces() -> None:
    nas = NasConfigFactory(share_path="/export/my media", mount_point="/mnt/my media")
    entry = build_fstab_entry(nas, puid=1000, pgid=1000)
    assert entry.startswith(r"192.168.1.50:/export/my\040media /mnt/my\040media nfs ")
    assert "_netdev" in entry and "nofail" in entry and "x-systemd.automount" in entry


def test_smb_guest_fstab_entry() -> None:
    entry = build_fstab_entry(NasConfigFactory(smb_guest_share=True), puid=1001, pgid=1002)
    assert entry.startswith("//192.168.1.50/media /mnt/media cifs guest,uid=1001,gid=1002,")


def test_smb_credentials_fstab_entry(tmp_path: Path) -> None:
    creds = tmp_path / ".smbcreds"
    nas = NasConfigFactory(smb_with_creds=True, share_path="/media")
    entry = build_fstab_entry(nas, puid=1000, pgid=1000, credentials_file=creds)
    assert entry.startswith(f"//192.168.1.50/media /mnt/media cifs credentials={creds},")


@given(
    protocol=st.sampled_from(["nfs", "smb"]),
    host=_host,
    share=_share_name,
    mount=st.from_regex(r"/[a-z ]{1,12}(/[a-z ]{1,8}){0,2}", fullmatch=True),
    puid=st.integers(0, 65535),
    pgid=st.integers(0, 65535),
)
def test_fstab_entry_always_has_six_fields(
    protocol: str, host: str, share: str, mount: str, puid: int, pgid: int
) -> None:
    nas = NasConfig(protocol=protocol, host=host, share_path=share, mount_point=mount)  # type: ignore[arg-type]
    entry = build_fstab_entry(nas, puid=puid, pgid=pgid)
    fields = entry.split()
    assert len(fields) == 6
    assert fields[2] == ("nfs" if protocol == "nfs" else "cifs")
    assert fields[4:] == ["0", "0"]
    assert "nofail" in fields[3]


# ---------- parsers

SHOWMOUNT = """Export list for nas.local:
/export/media   192.168.1.0/24
/export/backup  *
/export/media   10.0.0.0/8
not-a-path
"""

SMBCLIENT = """
\tSharename       Type      Comment
\t---------       ----      -------
\tmedia           Disk      Media library
\tIPC$            IPC       IPC Service
\tADMIN$          Disk      Remote Admin
\tprinter1        Printer   Office printer
\tmy share        Disk
\tmedia           Disk      duplicate

\tServer               Comment
\t---------            -------
\tNAS                  Disk      should be ignored
"""


def test_parse_showmount_dedupes_and_skips_noise() -> None:
    shares = parse_showmount_output("nas.local", SHOWMOUNT)
    assert [s.share_path for s in shares] == ["/export/media", "/export/backup"]
    assert shares[0].description == "Allowed: 192.168.1.0/24"
    assert shares[1].description == "Allowed: *"
    assert all(s.protocol == "nfs" and s.host == "nas.local" for s in shares)


def test_parse_smbclient_only_user_disk_shares() -> None:
    shares = parse_smbclient_output("nas", SMBCLIENT)
    assert [(s.share_path, s.description) for s in shares] == [
        ("media", "Media library"),
        ("my share", ""),
    ]


@given(host=_host, stdout=st.text(max_size=300))
def test_parsers_never_crash_on_arbitrary_output(host: str, stdout: str) -> None:
    for share in parse_showmount_output(host, stdout):
        assert share.share_path.startswith("/")
    for share in parse_smbclient_output(host, stdout):
        assert not share.share_path.endswith("$")


@given(
    exports=st.lists(st.from_regex(r"/[a-z]{1,8}(/[a-z]{1,8}){0,2}", fullmatch=True), max_size=8)
)
def test_showmount_round_trip(exports: list[str]) -> None:
    stdout = "Export list for h:\n" + "\n".join(f"{e} *" for e in exports)
    paths = [s.share_path for s in parse_showmount_output("h", stdout)]
    assert paths == list(dict.fromkeys(exports))


@given(
    names=st.lists(
        st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,10}\$?", fullmatch=True), max_size=8, unique=True
    )
)
def test_smbclient_round_trip(names: list[str]) -> None:
    rows = "\n".join(f"\t{n:<15} Disk      comment" for n in names)
    stdout = f"\tSharename       Type      Comment\n\t---------       ----      -------\n{rows}\n"
    parsed = [s.share_path for s in parse_smbclient_output("h", stdout)]
    assert parsed == [n for n in names if not n.endswith("$")]


# ---------- discovery via run_cmd


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, fake_runner: FakeRunner) -> FakeRunner:
    monkeypatch.setattr(nas_mod, "run_cmd", fake_runner)
    return fake_runner


def test_discover_nfs_success(runner: FakeRunner) -> None:
    runner.on("showmount", stdout=SHOWMOUNT)
    shares, err = discover_nfs_shares("nas.local")
    assert err is None and len(shares) == 2


@pytest.mark.parametrize(
    ("exc", "msg"),
    [
        (FileNotFoundError(), "showmount not installed"),
        (subprocess.TimeoutExpired("showmount", 8), "timed out"),
    ],
)
def test_discover_nfs_errors(runner: FakeRunner, exc: BaseException, msg: str) -> None:
    runner.on("showmount", raises=exc)
    shares, err = discover_nfs_shares("nas")
    assert shares == [] and err is not None and msg in err


def test_discover_nfs_nonzero_exit(runner: FakeRunner) -> None:
    runner.on("showmount", returncode=1, stderr="  RPC: Program not registered ")
    assert discover_nfs_shares("nas") == ([], "RPC: Program not registered")
    runner.on("showmount", returncode=1)
    assert discover_nfs_shares("nas") == ([], "NFS export query failed")


def test_discover_smb_guest(runner: FakeRunner) -> None:
    runner.on("smbclient", stdout=SMBCLIENT)
    shares, err = discover_smb_shares("nas")
    assert err is None and len(shares) == 2
    assert runner.calls[0] == ["smbclient", "-L", "//nas", "-N"]


def test_discover_smb_with_credentials_uses_temp_auth_file(runner: FakeRunner) -> None:
    seen: dict[str, str] = {}

    def capture(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        auth = Path(cmd[cmd.index("-A") + 1])
        seen["content"] = auth.read_text()
        seen["mode"] = oct(auth.stat().st_mode & 0o777)
        seen["path"] = str(auth)
        return subprocess.CompletedProcess(cmd, 0, stdout=SMBCLIENT, stderr="")

    runner.rules.insert(0, (("smbclient",), capture))
    shares, err = discover_smb_shares("nas", username="bob", password="pw", guest=False)
    assert err is None and shares
    assert seen["content"] == "username=bob\npassword=pw\n"
    assert seen["mode"] == "0o600"
    assert not Path(seen["path"]).exists(), "temporary auth file must be removed"


@pytest.mark.parametrize(
    ("exc", "msg"),
    [
        (FileNotFoundError(), "smbclient not installed"),
        (subprocess.TimeoutExpired("smbclient", 8), "timed out"),
    ],
)
def test_discover_smb_errors(runner: FakeRunner, exc: BaseException, msg: str) -> None:
    runner.on("smbclient", raises=exc)
    shares, err = discover_smb_shares("nas")
    assert shares == [] and err is not None and msg in err


def test_discover_smb_failure_reports_last_line(runner: FakeRunner) -> None:
    runner.on("smbclient", returncode=1, stderr="line one\nNT_STATUS_LOGON_FAILURE\n")
    assert discover_smb_shares("nas") == ([], "NT_STATUS_LOGON_FAILURE")
    runner.on("smbclient", returncode=1)
    assert discover_smb_shares("nas") == ([], "SMB share enumeration failed")


def test_discover_smb_empty_success(runner: FakeRunner) -> None:
    runner.on("smbclient", stdout="")
    assert discover_smb_shares("nas") == ([], None)


class _FakeSocket:
    def __enter__(self) -> _FakeSocket:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_check_nas_reachable_via_tcp(monkeypatch: pytest.MonkeyPatch, runner: FakeRunner) -> None:
    ports: list[int] = []

    def fake_connect(addr: tuple[str, int], timeout: float) -> _FakeSocket:
        ports.append(addr[1])
        if addr[1] == 445:
            return _FakeSocket()
        raise OSError("refused")

    monkeypatch.setattr(nas_mod.socket, "create_connection", fake_connect)
    assert check_nas_reachable("nas")
    assert ports == [2049, 445]
    assert runner.calls == []


@pytest.mark.parametrize(
    ("rc", "raises", "expected"),
    [(0, None, True), (1, None, False), (0, OSError("no ping"), False)],
)
def test_check_nas_reachable_ping_fallback(
    monkeypatch: pytest.MonkeyPatch,
    runner: FakeRunner,
    rc: int,
    raises: BaseException | None,
    expected: bool,
) -> None:
    def refuse(addr: tuple[str, int], timeout: float) -> _FakeSocket:
        raise OSError("refused")

    monkeypatch.setattr(nas_mod.socket, "create_connection", refuse)
    runner.on("ping", returncode=rc, raises=raises)
    assert check_nas_reachable("nas", timeout=2.0) is expected


# ---------- credentials & mounts


def test_write_smb_credentials(tmp_path: Path) -> None:
    path = tmp_path / "etc" / ".smbcredentials"
    write_smb_credentials("bob", "pw", path=path)
    assert path.read_text() == "username=bob\npassword=pw\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_write_smb_credentials_dry_run(tmp_path: Path) -> None:
    path = tmp_path / "creds"
    write_smb_credentials("bob", "pw", path=path, dry_run=True)
    assert not path.exists()


def test_is_mount_active(runner: FakeRunner) -> None:
    runner.on("mountpoint", returncode=0)
    assert is_mount_active("/mnt/media")
    runner.on("mountpoint", returncode=32)
    assert not is_mount_active("/mnt/media")


def test_unmount_skips_missing_path(runner: FakeRunner, tmp_path: Path) -> None:
    unmount_nas(tmp_path / "nope", QUIET)
    assert runner.calls == []


def test_unmount_skips_inactive_mount(runner: FakeRunner, tmp_path: Path) -> None:
    runner.on("mountpoint", returncode=1)
    unmount_nas(tmp_path, QUIET)
    assert runner.commands("umount") == []


def test_unmount_dry_run(runner: FakeRunner, tmp_path: Path) -> None:
    unmount_nas(tmp_path, QUIET, dry_run=True)
    assert runner.commands("umount") == []


def test_unmount_falls_back_to_lazy(runner: FakeRunner, tmp_path: Path) -> None:
    runner.on("umount", returncode=1)
    unmount_nas(tmp_path, QUIET)
    assert runner.commands("umount") == [["umount", str(tmp_path)], ["umount", "-l", str(tmp_path)]]


@pytest.fixture
def system_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    paths = {
        "fstab": tmp_path / "fstab",
        "dropin": tmp_path / "docker.service.d" / "arr-mounts.conf",
        "snap_dropin": tmp_path / "snap.docker.dockerd.service.d" / "arr-mounts.conf",
        "creds": tmp_path / "etc" / ".smbcredentials",
    }
    monkeypatch.setattr(nas_mod, "FSTAB_PATH", paths["fstab"])
    monkeypatch.setattr(nas_mod, "DOCKER_MOUNT_DROPIN", paths["dropin"])
    monkeypatch.setattr(nas_mod, "SNAP_DOCKER_MOUNT_DROPIN", paths["snap_dropin"])
    monkeypatch.setattr(nas_mod, "SMB_CREDENTIALS_FILE", paths["creds"])
    return paths


def test_docker_dependency_written_and_cleared(
    runner: FakeRunner, system_paths: dict[str, Path]
) -> None:
    configure_docker_mount_dependency("/mnt/media")
    assert system_paths["dropin"].read_text() == "[Unit]\nRequiresMountsFor=/mnt/media\n"
    configure_docker_mount_dependency(None)
    assert not system_paths["dropin"].exists()
    assert runner.commands("systemctl") == [["systemctl", "daemon-reload"]] * 2


def test_docker_dependency_targets_snap_dockerd(
    runner: FakeRunner, system_paths: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_docker_mount_dependency("/mnt/media")  # apt Docker first
    monkeypatch.setattr(snap_docker, "snap_docker_path", lambda: "/snap/bin/docker")
    configure_docker_mount_dependency("/mnt/media")
    assert system_paths["snap_dropin"].read_text() == "[Unit]\nRequiresMountsFor=/mnt/media\n"
    assert not system_paths["dropin"].exists()


def test_docker_dependency_dry_run(runner: FakeRunner, system_paths: dict[str, Path]) -> None:
    configure_docker_mount_dependency("/mnt/media", dry_run=True)
    assert runner.calls == []
    assert not system_paths["dropin"].exists()


def test_apply_nas_mount_nfs(
    runner: FakeRunner, system_paths: dict[str, Path], tmp_path: Path
) -> None:
    mount = tmp_path / "mnt" / "media"
    system_paths["fstab"].write_text("UUID=root / ext4 defaults 0 1\n")
    runner.on("mountpoint", returncode=1)
    nas = NasConfigFactory(mount_point=str(mount))
    apply_nas_mount(nas, old_mount_point=None, puid=1000, pgid=1000, console=QUIET)

    fstab = system_paths["fstab"].read_text()
    assert fstab.startswith("UUID=root / ext4 defaults 0 1\n\n" + FSTAB_BEGIN_MARKER)
    assert f"192.168.1.50:/export/media {mount} nfs" in fstab
    assert mount.is_dir()
    assert runner.commands("mount") == [["mount", str(mount)]]
    assert system_paths["dropin"].exists()


def test_apply_nas_mount_remounts_active_and_unmounts_old(
    runner: FakeRunner, system_paths: dict[str, Path], tmp_path: Path
) -> None:
    old = tmp_path / "old"
    old.mkdir()
    mount = tmp_path / "new"
    mount.mkdir()
    apply_nas_mount(
        NasConfigFactory(mount_point=str(mount)),
        old_mount_point=str(old),
        puid=1000,
        pgid=1000,
        console=QUIET,
    )
    umounts = runner.commands("umount")
    assert ["umount", str(old)] in umounts
    assert ["umount", str(mount)] in umounts


def test_apply_nas_mount_smb_writes_credentials(
    runner: FakeRunner,
    system_paths: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[tuple[str, str]] = []
    monkeypatch.setattr(
        nas_mod,
        "write_smb_credentials",
        lambda u, p, dry_run=False: written.append((u, p)),
    )
    runner.on("mountpoint", returncode=1)
    nas = NasConfigFactory(smb_with_creds=True, mount_point=str(tmp_path / "m"))
    apply_nas_mount(nas, old_mount_point=None, puid=1, pgid=1, smb_password="pw", console=QUIET)
    assert written == [("nasuser", "pw")]
    assert "credentials=" in system_paths["fstab"].read_text()


def test_apply_nas_mount_smb_without_password_or_file_fails(
    runner: FakeRunner, system_paths: dict[str, Path], tmp_path: Path
) -> None:
    runner.on("mountpoint", returncode=1)
    nas = NasConfigFactory(smb_with_creds=True, mount_point=str(tmp_path / "m"))
    with pytest.raises(RuntimeError, match="SMB password is required"):
        apply_nas_mount(nas, old_mount_point=None, puid=1, pgid=1, console=QUIET)


def test_apply_nas_mount_dry_run_writes_nothing(
    runner: FakeRunner, system_paths: dict[str, Path], tmp_path: Path
) -> None:
    runner.on("mountpoint", returncode=1)
    nas = NasConfigFactory(smb_with_creds=True, mount_point=str(tmp_path / "m"))
    apply_nas_mount(nas, old_mount_point=None, puid=1, pgid=1, console=QUIET, dry_run=True)
    assert not system_paths["fstab"].exists()
    assert runner.commands("mount") == []


def test_apply_nas_mount_failure_raises(
    runner: FakeRunner, system_paths: dict[str, Path], tmp_path: Path
) -> None:
    runner.on("mountpoint", returncode=1)
    runner.on("mount", returncode=32, stderr="mount error(13): Permission denied")
    nas = NasConfigFactory(mount_point=str(tmp_path / "m"))
    with pytest.raises(RuntimeError, match="Permission denied"):
        apply_nas_mount(nas, old_mount_point=None, puid=1, pgid=1, console=QUIET)


def test_apply_nas_mount_failure_tolerated_when_automount_active(
    runner: FakeRunner, system_paths: dict[str, Path], tmp_path: Path
) -> None:
    states = iter([1, 0])  # inactive before mount, active after automount
    runner.rules.insert(
        0,
        (
            ("mountpoint",),
            lambda cmd: subprocess.CompletedProcess(cmd, next(states), stdout="", stderr=""),
        ),
    )
    runner.on("mount", returncode=32)
    nas = NasConfigFactory(mount_point=str(tmp_path / "m"))
    apply_nas_mount(nas, old_mount_point=None, puid=1, pgid=1, console=QUIET)


def test_apply_nas_mount_none_clears_managed_block(
    runner: FakeRunner, system_paths: dict[str, Path], tmp_path: Path
) -> None:
    system_paths["fstab"].write_text(
        f"UUID=root / ext4 defaults 0 1\n\n{FSTAB_BEGIN_MARKER}\nx\n{FSTAB_END_MARKER}\n"
    )
    system_paths["creds"].parent.mkdir(parents=True)
    system_paths["creds"].write_text("username=a\n")
    runner.on("mountpoint", returncode=1)
    apply_nas_mount(None, old_mount_point=str(tmp_path / "gone"), puid=1, pgid=1, console=QUIET)
    assert system_paths["fstab"].read_text() == "UUID=root / ext4 defaults 0 1\n"
    assert not system_paths["creds"].exists()
    assert runner.commands("systemctl") == [["systemctl", "daemon-reload"]]


def test_apply_nas_mount_none_dry_run(runner: FakeRunner, system_paths: dict[str, Path]) -> None:
    system_paths["fstab"].write_text("keep\n")
    apply_nas_mount(None, old_mount_point=None, puid=1, pgid=1, console=QUIET, dry_run=True)
    assert system_paths["fstab"].read_text() == "keep\n"
    assert runner.calls == []
