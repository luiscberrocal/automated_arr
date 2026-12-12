"""NAS share discovery (NFS & SMB) and boot-resilient fstab/systemd mount management."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import tempfile
from pathlib import Path

from rich.console import Console

from arr_installer.constants import (
    DOCKER_MOUNT_DROPIN,
    FSTAB_BEGIN_MARKER,
    FSTAB_END_MARKER,
    FSTAB_PATH,
    SMB_CREDENTIALS_FILE,
    SNAP_DOCKER_MOUNT_DROPIN,
)
from arr_installer.models import NasConfig, NasShare
from arr_installer.system import snap_docker
from arr_installer.system.ubuntu import run_cmd

_SMB_ROW_RE = re.compile(r"^\s*(.+?)\s+(Disk|IPC|Printer)\s*(.*)$")


def check_nas_reachable(host: str, timeout: float = 3.0) -> bool:
    """Quick TCP/ICMP reachability check for common NAS ports (NFS 2049/111, SMB 445)."""
    for port in (2049, 445, 111):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    # Fallback to single ping
    try:
        res = run_cmd(
            ["ping", "-c", "1", "-W", str(int(timeout)), host],
            check=False,
            capture=True,
            timeout=int(timeout) + 2,
        )
        return res.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def parse_showmount_output(host: str, stdout: str) -> list[NasShare]:
    """Parse `showmount -e <host>` output into NasShare entries."""
    shares: list[NasShare] = []
    seen: set[str] = set()
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("export list"):
            continue
        if not line.startswith("/"):
            continue
        parts = line.split()
        export_path = parts[0]
        allowed = " ".join(parts[1:]) if len(parts) > 1 else ""
        if export_path not in seen:
            seen.add(export_path)
            shares.append(
                NasShare(
                    protocol="nfs",
                    host=host,
                    share_path=export_path,
                    description=f"Allowed: {allowed}" if allowed else "",
                )
            )
    return shares


def parse_smbclient_output(host: str, stdout: str) -> list[NasShare]:
    """Parse `smbclient -L //<host>` output into non-admin Disk NasShare entries."""
    shares: list[NasShare] = []
    seen: set[str] = set()
    in_table = False
    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("Sharename") and "Type" in stripped:
            in_table = True
            continue
        if stripped.startswith("---------"):
            continue
        if in_table and not stripped:
            # Blank line marks end of share table before Server/Workgroup tables
            in_table = False
            continue
        if not in_table:
            continue

        match = _SMB_ROW_RE.match(raw_line)
        if not match:
            continue
        share_name, share_type, comment = (
            match.group(1).strip(),
            match.group(2).strip(),
            match.group(3).strip(),
        )
        if share_type != "Disk":
            continue
        if share_name.endswith("$"):
            continue
        if share_name not in seen:
            seen.add(share_name)
            shares.append(
                NasShare(
                    protocol="smb",
                    host=host,
                    share_path=share_name,
                    description=comment,
                )
            )
    return shares


def discover_nfs_shares(host: str, timeout: int = 8) -> tuple[list[NasShare], str | None]:
    """Discover NFS exports on a NAS server via `showmount -e`."""
    try:
        res = run_cmd(
            ["showmount", "-e", host],
            check=False,
            capture=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return [], "showmount not installed (nfs-common required)"
    except subprocess.TimeoutExpired:
        return [], "NFS discovery timed out (port 111/mountd may be closed)"

    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        return [], err or "NFS export query failed"

    return parse_showmount_output(host, res.stdout), None


def discover_smb_shares(
    host: str,
    *,
    username: str | None = None,
    password: str | None = None,
    guest: bool = True,
    timeout: int = 8,
) -> tuple[list[NasShare], str | None]:
    """Discover SMB/CIFS shares on a NAS server via `smbclient -L`."""
    tmp_auth: Path | None = None
    try:
        cmd = ["smbclient", "-L", f"//{host}", "-g"] if False else ["smbclient", "-L", f"//{host}"]
        if guest or not username:
            cmd.append("-N")
        else:
            fd, tmp_name = tempfile.mkstemp(prefix="arr-smb-", text=True)
            tmp_auth = Path(tmp_name)
            os.chmod(tmp_auth, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"username={username}\n")
                fh.write(f"password={password or ''}\n")
            cmd.extend(["-A", str(tmp_auth)])

        res = run_cmd(cmd, check=False, capture=True, timeout=timeout)
    except FileNotFoundError:
        return [], "smbclient not installed"
    except subprocess.TimeoutExpired:
        return [], "SMB discovery timed out (port 445 may be closed)"
    finally:
        if tmp_auth and tmp_auth.exists():
            tmp_auth.unlink(missing_ok=True)

    shares = parse_smbclient_output(host, res.stdout)
    if shares:
        return shares, None

    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip().splitlines()
        msg = err[-1] if err else "SMB share enumeration failed"
        return [], msg
    return [], None


def build_fstab_entry(
    nas: NasConfig,
    *,
    puid: int,
    pgid: int,
    credentials_file: Path = SMB_CREDENTIALS_FILE,
) -> str:
    """Build a boot-safe `/etc/fstab` line for NFS or SMB NAS storage."""
    mount_point = nas.mount_point.replace(" ", r"\040")
    if nas.protocol == "nfs":
        export = nas.share_path.replace(" ", r"\040")
        opts = "defaults,_netdev,nofail,x-systemd.automount,x-systemd.idle-timeout=0,noatime"
        return f"{nas.host}:{export} {mount_point} nfs {opts} 0 0"

    # SMB / CIFS
    share = nas.share_path.lstrip("/").replace(" ", r"\040")
    auth_opt = (
        "guest" if nas.smb_guest or not nas.smb_username else f"credentials={credentials_file}"
    )
    opts = (
        f"{auth_opt},uid={puid},gid={pgid},file_mode=0664,dir_mode=0775,"
        "iocharset=utf8,vers=3.0,_netdev,nofail,x-systemd.automount,x-systemd.idle-timeout=0"
    )
    return f"//{nas.host}/{share} {mount_point} cifs {opts} 0 0"


def update_fstab_managed_block(
    fstab_content: str,
    entry: str | None,
) -> str:
    """Insert, replace, or remove the managed arr-stack mount block in fstab text."""
    lines = fstab_content.splitlines()
    out: list[str] = []
    # Lines seen since a BEGIN marker; dropped only once the matching END marker is found.
    pending: list[str] | None = None
    for line in lines:
        if line.strip() == FSTAB_BEGIN_MARKER:
            if pending is not None:
                out.extend(pending)
            pending = []
            continue
        if line.strip() == FSTAB_END_MARKER:
            pending = None
            continue
        if pending is not None:
            pending.append(line)
        else:
            out.append(line)
    # An unterminated block is not ours to delete: keep everything after the stray BEGIN.
    if pending is not None:
        out.extend(pending)

    # Trim trailing blank lines cleanly before re-appending
    while out and out[-1] == "":
        out.pop()

    if entry:
        if out:
            out.append("")
        out.append(FSTAB_BEGIN_MARKER)
        out.append(entry)
        out.append(FSTAB_END_MARKER)

    return "\n".join(out) + "\n"


def write_smb_credentials(
    username: str,
    password: str,
    *,
    path: Path = SMB_CREDENTIALS_FILE,
    dry_run: bool = False,
) -> None:
    """Write root-only 0600 SMB credentials file."""
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(f"username={username}\npassword={password}\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)
    path.chmod(0o600)


def is_mount_active(mount_point: str | Path) -> bool:
    """Check whether a path is currently an active mountpoint."""
    res = run_cmd(["mountpoint", "-q", str(mount_point)], check=False, capture=True)
    return res.returncode == 0


def unmount_nas(mount_point: str | Path, console: Console, *, dry_run: bool = False) -> None:
    """Cleanly unmount an existing NAS mountpoint if mounted."""
    mp = Path(mount_point)
    if not mp.exists() or not is_mount_active(mp):
        return
    console.print(f"Unmounting previous NAS mount at [cyan]{mp}[/cyan]...")
    if dry_run:
        console.print("[dim](dry-run) Skipping umount.[/dim]")
        return
    res = run_cmd(["umount", str(mp)], check=False, capture=True)
    if res.returncode != 0:
        run_cmd(["umount", "-l", str(mp)], check=False, capture=True)


def configure_docker_mount_dependency(
    mount_point: str | None,
    *,
    dry_run: bool = False,
) -> None:
    """Ensure Docker waits for NAS mount before starting containers (or clear drop-in)."""
    if dry_run:
        return
    # The drop-in must target the unit that actually runs dockerd: snap Docker has its own.
    if snap_docker.snap_docker_path():
        dropin, other = SNAP_DOCKER_MOUNT_DROPIN, DOCKER_MOUNT_DROPIN
    else:
        dropin, other = DOCKER_MOUNT_DROPIN, SNAP_DOCKER_MOUNT_DROPIN
    other.unlink(missing_ok=True)
    if mount_point:
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text(
            f"[Unit]\nRequiresMountsFor={mount_point}\n",
            encoding="utf-8",
        )
    else:
        dropin.unlink(missing_ok=True)

    run_cmd(["systemctl", "daemon-reload"], check=False, capture=True)


def apply_nas_mount(
    nas: NasConfig | None,
    *,
    old_mount_point: str | None,
    puid: int,
    pgid: int,
    smb_password: str = "",
    console: Console,
    dry_run: bool = False,
) -> None:
    """Apply or remove NAS fstab mount + Docker systemd mount dependency."""
    # If migrating away from an old mount point, unmount it first
    if old_mount_point and (nas is None or old_mount_point != nas.mount_point):
        unmount_nas(old_mount_point, console, dry_run=dry_run)

    if nas is None:
        console.print("Removing managed NAS mount from /etc/fstab (switching to local storage)...")
        if not dry_run and FSTAB_PATH.exists():
            updated = update_fstab_managed_block(FSTAB_PATH.read_text(encoding="utf-8"), None)
            FSTAB_PATH.write_text(updated, encoding="utf-8")
            SMB_CREDENTIALS_FILE.unlink(missing_ok=True)
        configure_docker_mount_dependency(None, dry_run=dry_run)
        console.print("[green]✓[/green] NAS mount configuration cleared.")
        return

    # If the same mount point is currently mounted with different settings, remount cleanly
    if is_mount_active(nas.mount_point):
        unmount_nas(nas.mount_point, console, dry_run=dry_run)

    if nas.protocol == "smb" and not nas.smb_guest and nas.smb_username:
        if smb_password:
            write_smb_credentials(nas.smb_username, smb_password, dry_run=dry_run)
        elif not SMB_CREDENTIALS_FILE.exists() and not dry_run:
            raise RuntimeError(
                f"SMB password is required to create credentials file at {SMB_CREDENTIALS_FILE}."
            )

    entry = build_fstab_entry(nas, puid=puid, pgid=pgid)
    console.print(
        f"Configuring {nas.protocol.upper()} mount [cyan]{nas.host}:{nas.share_path}[/cyan] "
        f"→ [cyan]{nas.mount_point}[/cyan]"
    )
    if dry_run:
        console.print(f"[dim](dry-run) Would write fstab entry:[/dim]\n  {entry}")
        return

    Path(nas.mount_point).mkdir(parents=True, exist_ok=True)
    current_fstab = FSTAB_PATH.read_text(encoding="utf-8") if FSTAB_PATH.exists() else ""
    updated = update_fstab_managed_block(current_fstab, entry)
    FSTAB_PATH.write_text(updated, encoding="utf-8")

    configure_docker_mount_dependency(nas.mount_point, dry_run=False)

    # Trigger mount and verify accessibility
    res = run_cmd(["mount", nas.mount_point], check=False, capture=True)
    if res.returncode != 0:
        # systemd automount unit may already handle mounting upon access
        if not is_mount_active(nas.mount_point):
            err = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"Failed to mount {nas.mount_point}: {err}")

    # Touch/list mountpoint to trigger automount if needed
    list(Path(nas.mount_point).iterdir())
    console.print(f"[green]✓[/green] NAS mounted and verified at {nas.mount_point}.")
