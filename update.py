#!/usr/bin/env python3
"""Safely check for and install NetSpeed updates from the official main branch.

The browser-facing service never updates itself. A daily, unprivileged systemd
check reports new commits; an administrator explicitly applies them with
``sudo netspeed-update --apply``.
"""
from __future__ import annotations

import argparse
import grp
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

REPOSITORY = "mikeehendricks/speedtest"
TRACKED_REF = "main"
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}"
ARCHIVE_ROOT_PREFIX = "speedtest-"
INSTALL_DIR = Path("/opt/netspeed")
REVISION_FILE = INSTALL_DIR / "REVISION"
UPDATE_SCRIPT_PATH = Path("/usr/local/libexec/netspeed-update.py")
WRAPPER_PATH = Path("/usr/local/sbin/netspeed-update")
MAX_JSON_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 10_000
MAX_SOURCE_FILE_BYTES = 8 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class FileTarget:
    path: Path
    mode: int
    group: str


UPDATE_TARGETS: dict[str, FileTarget] = {
    "server.py": FileTarget(INSTALL_DIR / "server.py", 0o640, "netspeed"),
    "static/index.html": FileTarget(INSTALL_DIR / "static/index.html", 0o640, "netspeed"),
    "static/styles.css": FileTarget(INSTALL_DIR / "static/styles.css", 0o640, "netspeed"),
    "static/app.js": FileTarget(INSTALL_DIR / "static/app.js", 0o640, "netspeed"),
    "update.py": FileTarget(UPDATE_SCRIPT_PATH, 0o755, "root"),
    "deploy/netspeed.service": FileTarget(
        Path("/etc/systemd/system/netspeed.service"), 0o644, "root"
    ),
    "deploy/netspeed-update": FileTarget(WRAPPER_PATH, 0o755, "root"),
    "deploy/netspeed-update-check.service": FileTarget(
        Path("/etc/systemd/system/netspeed-update-check.service"), 0o644, "root"
    ),
    "deploy/netspeed-update-check.timer": FileTarget(
        Path("/etc/systemd/system/netspeed-update-check.timer"), 0o644, "root"
    ),
}


class UpdateError(Exception):
    """A safe update could not be completed."""


@dataclass(frozen=True)
class UpdateStatus:
    installed: str
    latest: str
    available: bool
    reason: str = ""


def _bounded_https_get(url: str, allowed_host: str, maximum_bytes: int, accept: str) -> bytes:
    if not url.startswith("https://"):
        raise UpdateError("Refusing a non-HTTPS update URL")
    request = Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "NetSpeed-self-hosted-updater",
        },
    )
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            final = urlsplit(response.geturl())
            if final.scheme != "https" or final.hostname != allowed_host:
                raise UpdateError("The update server redirected to an untrusted host")
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdecimal() and int(content_length) > maximum_bytes:
                raise UpdateError("The update response exceeds its size limit")
            body = response.read(maximum_bytes + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise UpdateError(f"Could not reach the update server: {error}") from error
    if len(body) > maximum_bytes:
        raise UpdateError("The update response exceeds its size limit")
    return body


def _github_json(url: str) -> dict[str, Any]:
    body = _bounded_https_get(
        url,
        "api.github.com",
        MAX_JSON_BYTES,
        "application/vnd.github+json",
    )
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise UpdateError("GitHub returned an invalid update response") from error
    if not isinstance(payload, dict):
        raise UpdateError("GitHub returned an invalid update response")
    return payload


def _valid_sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _installed_revision() -> str:
    try:
        revision = REVISION_FILE.read_text(encoding="ascii").strip()
    except OSError as error:
        raise UpdateError(
            f"Cannot read {REVISION_FILE}; reinstall NetSpeed from a Git checkout to enable updates"
        ) from error
    if not _valid_sha(revision):
        raise UpdateError(
            "This installation has no recorded Git revision; reinstall from a Git checkout to enable updates"
        )
    return revision


def _classify_comparison(comparison: dict[str, Any]) -> tuple[bool, str]:
    status = comparison.get("status")
    ahead_by = comparison.get("ahead_by")
    behind_by = comparison.get("behind_by")
    if not isinstance(ahead_by, int) or isinstance(ahead_by, bool):
        raise UpdateError("GitHub returned an invalid commit comparison")
    if not isinstance(behind_by, int) or isinstance(behind_by, bool):
        raise UpdateError("GitHub returned an invalid commit comparison")

    if status == "ahead" and ahead_by > 0 and behind_by == 0:
        return True, ""
    if status == "identical" and ahead_by == 0 and behind_by == 0:
        return False, ""
    return False, "installed revision is newer than or diverges from main; refusing to replace it"


def check_for_update() -> UpdateStatus:
    installed = _installed_revision()
    branch = _github_json(f"{API_ROOT}/commits/{TRACKED_REF}")
    latest = branch.get("sha")
    if not _valid_sha(latest):
        raise UpdateError("GitHub returned an invalid main-branch revision")
    if installed == latest:
        return UpdateStatus(installed, latest, False)

    comparison = _github_json(f"{API_ROOT}/compare/{installed}...{latest}")
    available, reason = _classify_comparison(comparison)
    return UpdateStatus(installed, latest, available, reason)


def _source_files_from_archive(archive_bytes: bytes, revision: str) -> dict[str, bytes]:
    root_name = f"{ARCHIVE_ROOT_PREFIX}{revision}"
    files: dict[str, bytes] = {}
    try:
        archive = tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz")
    except (tarfile.TarError, OSError) as error:
        raise UpdateError("The downloaded update is not a valid source archive") from error

    try:
        with archive:
            member_count = 0
            declared_bytes = 0
            for member in archive:
                member_count += 1
                declared_bytes += max(member.size, 0)
                if member_count > MAX_ARCHIVE_MEMBERS or declared_bytes > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                    raise UpdateError("The update archive exceeds its expansion limits")
                name = member.name
                if not name or "\\" in name:
                    raise UpdateError("The update archive contains an unsafe path")
                path = PurePosixPath(name)
                if path.is_absolute() or ".." in path.parts or not path.parts:
                    raise UpdateError("The update archive contains an unsafe path")
                if path.parts[0] != root_name:
                    raise UpdateError("The update archive has an unexpected root directory")
                if member.issym() or member.islnk():
                    raise UpdateError("The update archive contains a link, which is not allowed")
                relative = "/".join(path.parts[1:])
                if not relative or relative not in UPDATE_TARGETS:
                    continue
                if relative in files:
                    raise UpdateError(f"The update archive repeats {relative}")
                if not member.isfile():
                    raise UpdateError(f"The update archive contains an invalid {relative}")
                if member.size < 0 or member.size > MAX_SOURCE_FILE_BYTES:
                    raise UpdateError(f"The update archive contains an oversized {relative}")
                source = archive.extractfile(member)
                if source is None:
                    raise UpdateError(f"Could not read {relative} from the update archive")
                with source:
                    data = source.read(MAX_SOURCE_FILE_BYTES + 1)
                if len(data) != member.size or len(data) > MAX_SOURCE_FILE_BYTES:
                    raise UpdateError(f"The update archive contains an invalid {relative}")
                files[relative] = data
    except tarfile.TarError as error:
        raise UpdateError("The downloaded update archive is corrupted") from error

    missing = sorted(set(UPDATE_TARGETS) - set(files))
    if missing:
        raise UpdateError(f"The update archive is missing required files: {', '.join(missing)}")

    for name in ("server.py", "update.py"):
        try:
            compile(files[name].decode("utf-8"), name, "exec")
        except (UnicodeDecodeError, SyntaxError) as error:
            raise UpdateError(f"The update contains invalid Python in {name}") from error
    return files


def _download_source_files(revision: str) -> dict[str, bytes]:
    if not _valid_sha(revision):
        raise UpdateError("Refusing to download an invalid Git revision")
    url = f"https://codeload.github.com/{REPOSITORY}/tar.gz/{revision}"
    archive = _bounded_https_get(
        url,
        "codeload.github.com",
        MAX_ARCHIVE_BYTES,
        "application/vnd.github+json, application/octet-stream;q=0.9, */*;q=0.8",
    )
    return _source_files_from_archive(archive, revision)


@dataclass(frozen=True)
class FileBackup:
    data: bytes
    mode: int
    uid: int
    gid: int


def _write_atomically(path: Path, data: bytes, mode: int, uid: int, gid: int) -> None:
    if not path.parent.is_dir():
        raise UpdateError(f"Required installation directory is missing: {path.parent}")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.netspeed-update-",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.fchown(output.fileno(), uid, gid)
            os.fchmod(output.fileno(), mode)
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _capture_backup(path: Path) -> FileBackup:
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise UpdateError(f"Refusing to update a non-regular file: {path}")
        return FileBackup(path.read_bytes(), stat.S_IMODE(metadata.st_mode), metadata.st_uid, metadata.st_gid)
    except OSError as error:
        raise UpdateError(f"Cannot read the current installation file {path}: {error}") from error


def _run_systemctl(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("systemctl")
    if not executable:
        raise UpdateError("systemctl is not available; cannot safely restart NetSpeed")
    try:
        result = subprocess.run(
            [executable, *arguments],
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise UpdateError(f"systemctl {' '.join(arguments)} failed: {error}") from error
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise UpdateError(
            f"systemctl {' '.join(arguments)} failed"
            + (f": {detail[:400]}" if detail else "")
        )
    return result


def _reload_and_restart() -> None:
    _run_systemctl("daemon-reload")
    _run_systemctl("restart", "netspeed.service")
    for attempt in range(10):
        result = _run_systemctl("is-active", "--quiet", "netspeed.service", check=False)
        if result.returncode == 0:
            return
        if attempt < 9:
            time.sleep(1)
    raise UpdateError("NetSpeed did not become active after the restart")


def _apply_files(files: dict[str, bytes], revision: str) -> None:
    if os.geteuid() != 0:
        raise UpdateError("Applying an update requires root; run sudo netspeed-update --apply")
    if not _valid_sha(revision):
        raise UpdateError("Refusing to apply an invalid Git revision")
    try:
        netspeed_gid = grp.getgrnam("netspeed").gr_gid
    except KeyError as error:
        raise UpdateError("The netspeed service group is missing; reinstall the service first") from error

    targets: dict[Path, tuple[bytes, int, int]] = {}
    for source_name, target in UPDATE_TARGETS.items():
        group_id = netspeed_gid if target.group == "netspeed" else 0
        targets[target.path] = (files[source_name], target.mode, group_id)
    targets[REVISION_FILE] = (f"{revision}\n".encode("ascii"), 0o640, netspeed_gid)

    backups: dict[Path, FileBackup] = {path: _capture_backup(path) for path in targets}
    root_uid = 0
    try:
        for path, (data, mode, group_id) in targets.items():
            _write_atomically(path, data, mode, root_uid, group_id)
        _reload_and_restart()
    except Exception as error:
        try:
            for path, backup in backups.items():
                _write_atomically(path, backup.data, backup.mode, backup.uid, backup.gid)
            _reload_and_restart()
        except Exception as rollback_error:
            raise UpdateError(
                f"Update failed ({error}); automatic rollback also failed ({rollback_error}). "
                "Inspect the netspeed.service journal and restore the installation manually."
            ) from rollback_error
        raise UpdateError(f"Update failed and the previous files were restored: {error}") from error


def _print_status(status: UpdateStatus) -> None:
    if status.available:
        print(
            f"Update available: {status.installed[:7]} -> {status.latest[:7]} on {TRACKED_REF}. "
            "Run 'sudo netspeed-update --apply' to install it."
        )
    elif status.reason:
        print(f"No automatic update: {status.reason}.")
    else:
        print(f"NetSpeed is up to date ({status.latest[:7]} on {TRACKED_REF}).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check for or install NetSpeed updates from the official GitHub main branch."
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--check",
        action="store_true",
        help="check for an update without installing it (the default)",
    )
    action.add_argument(
        "--apply",
        action="store_true",
        help="download and install an available update, then restart NetSpeed",
    )
    arguments = parser.parse_args(argv)

    try:
        status = check_for_update()
        if not arguments.apply or not status.available:
            _print_status(status)
            return 0
        if os.geteuid() != 0:
            raise UpdateError("Applying an update requires root; run sudo netspeed-update --apply")
        files = _download_source_files(status.latest)
        _apply_files(files, status.latest)
        print(f"NetSpeed updated to {status.latest[:7]} and restarted successfully.")
        return 0
    except UpdateError as error:
        print(f"netspeed-update: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
