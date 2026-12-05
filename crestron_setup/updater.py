"""Update checking and self-update for the Crestron setup console."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import stat
import sys
import tempfile
from enum import Enum, auto
from pathlib import Path

import httpx
from rich.markup import escape

from . import __version__

GITHUB_REPO = "mikejobson/Crestron-Processor-Setup"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"


class InstallMethod(Enum):
    PYINSTALLER = auto()  # Standalone binary from GitHub release
    HOMEBREW = auto()
    SCOOP = auto()
    PIP = auto()  # pip / pipx / venv
    DEV = auto()  # editable install or running from source


def detect_install_method() -> InstallMethod:
    """Detect how the application was installed."""
    # PyInstaller sets sys._MEIPASS
    if getattr(sys, "_MEIPASS", None):
        # Check if it's managed by Homebrew or Scoop
        exe = Path(sys.executable).resolve()
        exe_str = str(exe)
        if "/Cellar/" in exe_str or "/homebrew/" in exe_str.lower():
            return InstallMethod.HOMEBREW
        if "\\scoop\\" in exe_str.lower():
            return InstallMethod.SCOOP
        return InstallMethod.PYINSTALLER

    # Check for Homebrew-managed Python package
    try:
        site = Path(__import__("crestron_setup").__file__).resolve()
        site_str = str(site)
        if "/Cellar/" in site_str or "/homebrew/" in site_str.lower():
            return InstallMethod.HOMEBREW
        if "\\scoop\\" in site_str.lower():
            return InstallMethod.SCOOP
    except Exception:
        pass

    # Dev install check
    if __version__ == "0.0.0-dev":
        return InstallMethod.DEV

    return InstallMethod.PIP


def check_for_update() -> tuple[str, str] | None:
    """Check GitHub for a newer release.

    Returns (latest_version, release_url) if an update is available,
    or None if already up-to-date or check fails.
    """
    try:
        resp = httpx.get(
            RELEASES_API,
            headers={"Accept": "application/vnd.github.v3+json"},
            timeout=5,
            follow_redirects=True,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None

    tag = data.get("tag_name", "")
    latest = tag.lstrip("v")
    current = __version__.split("+")[0]  # strip local part if any

    if not latest or not current:
        return None

    if _version_newer(latest, current):
        html_url = data.get("html_url", f"https://github.com/{GITHUB_REPO}/releases")
        return latest, html_url

    return None


def _version_newer(latest: str, current: str) -> bool:
    """Return True if latest is strictly newer than current."""
    try:
        lat = [int(x) for x in latest.split(".")]
        cur = [int(x) for x in current.split(".")]
        return lat > cur
    except ValueError:
        return False


def update_instructions(method: InstallMethod) -> str:
    """Return user-friendly update instructions for the install method."""
    if method == InstallMethod.HOMEBREW:
        return "brew upgrade crestron-setup"
    if method == InstallMethod.SCOOP:
        return "scoop update crestron-setup"
    if method == InstallMethod.PIP:
        return "pip install --upgrade crestron-setup"
    if method == InstallMethod.PYINSTALLER:
        return "Select 'Update Now' from the menu to download the latest version."
    return "Pull the latest changes and reinstall."


def _get_asset_name() -> str:
    """Return the expected release asset name for this platform."""
    if platform.system() == "Windows":
        return "crestron-setup-windows.exe"
    return "crestron-setup-macos"


CHECKSUMS_ASSET = "checksums.txt"
# The update replaces the program that holds device passwords, so it is
# only fetched from where GitHub serves release files.
_TRUSTED_DOWNLOAD_PREFIX = f"https://github.com/{GITHUB_REPO}/releases/download/"


def parse_checksums(text: str, name: str) -> str | None:
    """The SHA-256 that a ``sha256sum`` listing gives for ``name``, or None."""
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+\*?(.+)", line.strip())
        if match and match.group(2).strip() == name:
            return match.group(1).lower()
    return None


def _expected_checksum(assets: list, asset_name: str) -> str:
    """Fetch the release's checksum for ``asset_name``.

    Raises ValueError when the release does not give one: an update that
    cannot be checked is not installed.
    """
    url = None
    for asset in assets:
        if asset.get("name") == CHECKSUMS_ASSET:
            url = asset.get("browser_download_url")
            break
    if not url:
        raise ValueError(f"the release has no {CHECKSUMS_ASSET} to check the download against")
    if not str(url).startswith(_TRUSTED_DOWNLOAD_PREFIX):
        raise ValueError(f"{CHECKSUMS_ASSET} is not served from the project's releases")
    resp = httpx.get(url, timeout=15, follow_redirects=True)
    resp.raise_for_status()
    expected = parse_checksums(resp.text, asset_name)
    if not expected:
        raise ValueError(f"{CHECKSUMS_ASSET} has no entry for {asset_name}")
    return expected


def can_self_update(method: InstallMethod) -> bool:
    """Return True if we can perform an in-place binary update."""
    if method != InstallMethod.PYINSTALLER:
        return False
    exe = Path(sys.executable)
    # Check we can write to the executable's directory
    return os.access(exe.parent, os.W_OK)


def self_update(console) -> bool:
    """Download the latest release binary and replace the current executable.

    Returns True on success, False on failure.
    """
    try:
        resp = httpx.get(
            RELEASES_API,
            headers={"Accept": "application/vnd.github.v3+json"},
            timeout=5,
            follow_redirects=True,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        console.print(f"[red][FAIL][/red] Could not fetch release info: {exc}")
        return False

    asset_name = _get_asset_name()
    assets = [a for a in data.get("assets", []) if isinstance(a, dict)]
    download_url = None
    for asset in assets:
        if asset.get("name") == asset_name:
            download_url = asset.get("browser_download_url")
            break

    if not download_url:
        console.print(f"[red][FAIL][/red] No asset '{asset_name}' in latest release.")
        return False
    if not str(download_url).startswith(_TRUSTED_DOWNLOAD_PREFIX):
        console.print("[red][FAIL][/red] The release points somewhere other than "
                      "the project's GitHub releases. Not updated.")
        return False

    try:
        expected = _expected_checksum(assets, asset_name)
    except Exception as exc:
        console.print(f"[red][FAIL][/red] Cannot verify the update: "
                      f"{escape(str(exc))}. Not updated.")
        return False

    exe = Path(sys.executable).resolve()
    tag = data.get("tag_name", "unknown")

    console.print(f"[cyan][INFO][/cyan] Downloading {tag} ({asset_name})...")

    # Download to a temp file in the same directory (for atomic rename)
    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=exe.parent, prefix=".crestron-setup-update-"
    )
    try:
        with httpx.stream(
            "GET", download_url, follow_redirects=True, timeout=60
        ) as stream:
            stream.raise_for_status()
            total = int(stream.headers.get("content-length", 0))
            from rich.progress import (
                BarColumn,
                DownloadColumn,
                Progress,
                TransferSpeedColumn,
            )

            with Progress(
                "[progress.description]{task.description}",
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task("Downloading", total=total or None)
                digest = hashlib.sha256()
                with os.fdopen(tmp_fd, "wb") as f:
                    for chunk in stream.iter_bytes(8192):
                        f.write(chunk)
                        digest.update(chunk)
                        progress.advance(task, len(chunk))

        # Checked before the file is made executable or put in place.
        if digest.hexdigest() != expected:
            raise ValueError(
                "the download does not match the release checksum "
                f"(expected {expected[:12]}…, got {digest.hexdigest()[:12]}…); "
                "the running version was left in place")

        # Make executable
        tmp = Path(tmp_path)
        tmp.chmod(tmp.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

        # Replace current binary
        backup = exe.with_suffix(".bak")
        shutil.move(str(exe), str(backup))
        try:
            shutil.move(str(tmp), str(exe))
        except Exception:
            # Restore backup if move fails
            shutil.move(str(backup), str(exe))
            raise
        backup.unlink(missing_ok=True)

        console.print(f"[green][OK][/green] Updated to {tag}.")
        console.print("[cyan][INFO][/cyan] Restart the application to use the new version.")
        return True
    except Exception as exc:
        console.print(f"[red][FAIL][/red] Update failed: {escape(str(exc))}")
        # Clean up temp file
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False
