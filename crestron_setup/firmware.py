"""Firmware discovery, download, and version comparison."""

from __future__ import annotations

import os
import platform
import re
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import unquote

import httpx
from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TransferSpeedColumn,
)

from .models import Config, FirmwareSource

# Firmware filename pattern: {model}_{version}.puf or .zip
FW_PATTERN = re.compile(r"^(.+?)_([\d.]+)\.puf$", re.IGNORECASE)
FW_ZIP_PATTERN = re.compile(r"^(.+?)_([\d.]+(?:_r\d+)?)\.zip$", re.IGNORECASE)

_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ +()\-]*$")
_FW_SUFFIXES = (".puf", ".zip")

# Several devices of one model are provisioned at once.  Without this they
# would each download the same file to the same path at the same time.
_download_lock = threading.Lock()


class FirmwareFileError(Exception):
    """A downloaded or local firmware file must not be sent to a device."""


def is_version(value: str) -> bool:
    """True for a dotted numeric version such as ``2.8006.00284.01``."""
    return bool(value) and bool(_VERSION_RE.match(value.strip()))


def safe_firmware_name(name: str, fallback: str) -> str:
    """A file name that is safe to create inside the cache directory.

    The name comes from a server (JSON metadata or a Content-Disposition
    header).  Anything that is not a plain ``.puf``/``.zip`` file name —
    a path, a ``..``, a hidden file — is replaced by ``fallback``.
    """
    candidate = (name or "").strip().replace("\\", "/").split("/")[-1]
    if (
        candidate
        and _SAFE_NAME_RE.match(candidate)
        and ".." not in candidate
        and candidate.lower().endswith(_FW_SUFFIXES)
        and len(candidate) <= 200
    ):
        return candidate
    return fallback


def firmware_file_problem(path: Path, model: str = "") -> str | None:
    """Why ``path`` must not be sent to a device, or None if it looks sound.

    A firmware package is a ZIP archive.  A download that was cut short has
    no archive directory, so this catches it without reading the whole file.
    When the package names the models it is for and ``model`` is not one of
    them, that is a problem too.
    """
    try:
        if not zipfile.is_zipfile(path):
            return "not a complete firmware package (truncated download?)"
    except OSError as exc:
        return f"cannot be read: {exc}"
    if model:
        _version, supported = _parse_puf_metadata(path)
        if supported and model.upper() not in [m.upper() for m in supported]:
            listed = ", ".join(supported[:4]) + ("…" if len(supported) > 4 else "")
            return f"is for {listed}, not {model}"
    return None


def _fetch(
    url: str,
    dest: Path,
    headers: dict[str, str] | None = None,
    expected_hash: str = "",
    name_from_response: Callable[[httpx.Response], Path] | None = None,
    on_start: Callable[[Path, int | None], None] | None = None,
    on_chunk: Callable[[int], None] | None = None,
    size_hint: int | None = None,
) -> Path:
    """Download ``url`` and return where it was saved.

    The body is written to a ``.part`` file and only renamed into place
    once it is complete, its hash (when one is expected) matches and it is
    a readable archive.  A failed or interrupted download therefore never
    leaves something in the cache that looks like firmware.

    ``name_from_response`` may pick the final path once the response
    headers are known.  Raises httpx errors, OSError or FirmwareFileError.
    """
    part: Path | None = None
    try:
        with httpx.stream(
            "GET", url, headers=headers or {}, follow_redirects=True, timeout=300,
        ) as resp:
            resp.raise_for_status()
            if name_from_response:
                dest = name_from_response(resp)
            part = dest.with_name(dest.name + ".part")
            total = int(resp.headers.get("content-length", 0)) or size_hint or None
            if on_start:
                on_start(dest, total)
            with open(part, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    f.write(chunk)
                    if on_chunk:
                        on_chunk(len(chunk))

        if expected_hash:
            actual = _hash_file(part, expected_hash)
            if actual.lower() != expected_hash.lower():
                raise FirmwareFileError(
                    f"Hash mismatch — expected {expected_hash[:16]}…, "
                    f"got {actual[:16]}…"
                )
        problem = firmware_file_problem(part)
        if problem:
            raise FirmwareFileError(f"Download is {problem}")
        os.replace(part, dest)
        return dest
    except BaseException:
        if part is not None:
            try:
                part.unlink()
            except OSError:
                pass
        raise


def _download_error(exc: Exception) -> str:
    """One line describing a failed download."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, FirmwareFileError):
        return str(exc)
    if isinstance(exc, httpx.RequestError):
        return f"Download failed: {exc}"
    return f"Download error: {exc}"


# --------------------------------------------------------------------------- #
#  Firmware server API
# --------------------------------------------------------------------------- #


@dataclass
class FirmwareServerInfo:
    """Metadata returned by the firmware server API."""

    version: str
    filename: str
    file_hash: str
    file_size: int
    download_url: str
    compatible_models: list[str]


_MODEL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,39}")


def model_name_problem(name: str) -> str | None:
    """Why ``name`` cannot be used as a model name, or None.

    The name becomes a segment of the firmware server URL and part of a
    file name, so it is held to what a device prints in its prompt.
    """
    if not name.strip():
        return "Enter a model name, e.g. CP4"
    if not _MODEL_NAME_RE.fullmatch(name.strip()):
        return "A model name is letters, digits and hyphens only, e.g. CP4 or MC4-R"
    return None


def has_download_source(model: str, config: Config) -> bool:
    """True if firmware for ``model`` could be downloaded: a firmware server
    is configured, or the model has a direct URL."""
    if config.firmware_server:
        return True
    source = config.firmware_urls.get(model.upper())
    return bool(source and source.url)


def query_firmware_server(
    model: str, server_url: str
) -> FirmwareServerInfo | None:
    """Query the firmware server API for the latest firmware metadata.

    Fetches {server_url}/{MODEL}/latest.json and parses the response.
    Returns None if the server is not configured, unreachable, or has no
    firmware for this model.
    """
    if not server_url:
        return None

    url = f"{server_url.rstrip('/')}/{model.upper()}/latest.json"
    try:
        resp = httpx.get(url, timeout=15, follow_redirects=True)
        resp.raise_for_status()
        data = resp.json()
        return FirmwareServerInfo(
            version=data.get("version", ""),
            filename=data.get("originalFileName", ""),
            file_hash=data.get("fileHash", ""),
            file_size=int(data.get("fileSizeBytes", 0)),
            download_url=data.get("downloadUrl", ""),
            compatible_models=data.get("compatibleModels", []),
        )
    except Exception:
        return None


def download_from_server(
    info: FirmwareServerInfo,
    console: Console | None = None,
) -> tuple[Path | None, str]:
    """Download firmware using the signed URL from the firmware server.

    Verifies the SHA256 hash after download if provided.
    Returns (local_path, status_message). The path is None on failure and
    the status message describes what happened (useful for headless callers).
    """
    if not info.download_url:
        return None, "No download URL in server response"

    cache = _cache_dir()
    cache.mkdir(parents=True, exist_ok=True)

    version_tag = info.version if is_version(info.version) else "latest"
    dest_name = safe_firmware_name(info.filename, f"firmware_{version_tag}.puf")
    dest = cache / dest_name

    # Skip download if we already have this exact file
    if dest.exists() and info.file_hash:
        existing_hash = _hash_file(dest, info.file_hash)
        if existing_hash.lower() == info.file_hash.lower():
            if console:
                console.print(
                    f"[green][OK][/green] Already cached: {dest.name} (hash verified)"
                )
            return dest, "cached"

    if console:
        console.print(f"Downloading {dest_name}…")

    try:
        if console:
            with Progress(
                TextColumn("[bold]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task(dest_name, total=None)
                _fetch(
                    info.download_url, dest, expected_hash=info.file_hash,
                    size_hint=info.file_size or None,
                    on_start=lambda _d, total: progress.update(task, total=total),
                    on_chunk=lambda n: progress.advance(task, n),
                )
        else:
            _fetch(info.download_url, dest, expected_hash=info.file_hash,
                   size_hint=info.file_size or None)
    except Exception as e:
        msg = _download_error(e)
        if console:
            console.print(f"[red][FAIL][/red] {msg}")
        return None, msg

    if console:
        console.print(f"[green][OK][/green] Downloaded: {dest.name}")
        if info.file_hash:
            console.print("  [dim]Hash verified[/dim]")
    return dest, "downloaded"


def _hash_file(path: Path, expected_hash: str = "") -> str:
    """Compute a hex digest of a file, matching the algorithm to expected_hash length.

    MD5 = 32 hex chars, SHA256 = 64 hex chars. Defaults to SHA256.
    """
    import hashlib

    if len(expected_hash) == 32:
        h = hashlib.md5()
    else:
        h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _version_key(version: str) -> list[int]:
    """Numeric parts of a version; a part with no digits counts as 0."""
    key: list[int] = []
    for part in (version or "").strip().split("."):
        m = re.match(r"\d+", part.strip())
        key.append(int(m.group()) if m else 0)
    return key


def version_compare(v1: str, v2: str) -> int:
    """Compare two dot-separated version strings.

    Never raises: text that is not a clean version is compared on whatever
    numbers it has.  Callers that act on the answer (pushing firmware) must
    check both sides with ``is_version()`` first.

    Returns:
        1  if v1 > v2
        0  if v1 == v2
        -1 if v1 < v2
    """
    if v1 == v2:
        return 0
    parts1 = _version_key(v1)
    parts2 = _version_key(v2)
    max_len = max(len(parts1), len(parts2))
    for i in range(max_len):
        p1 = parts1[i] if i < len(parts1) else 0
        p2 = parts2[i] if i < len(parts2) else 0
        if p1 > p2:
            return 1
        if p1 < p2:
            return -1
    return 0


def _cache_dir() -> Path:
    """Return the platform-appropriate firmware cache directory."""
    if platform.system() == "Windows":
        base = os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")
        return Path(base) / "crestron-setup" / "firmware"
    return Path.home() / ".cache" / "crestron-setup" / "firmware"


def cache_info() -> tuple[Path, list[tuple[Path, int]]]:
    """Return the cache directory and a list of (path, size_bytes) for cached files."""
    cache = _cache_dir()
    files: list[tuple[Path, int]] = []
    if cache.exists():
        for f in sorted(cache.iterdir()):
            if f.is_file():
                files.append((f, f.stat().st_size))
    return cache, files


def clear_cache(paths: list[Path] | None = None) -> int:
    """Delete cached firmware files. If paths is None, delete all. Returns count deleted."""
    cache = _cache_dir()
    if not cache.exists():
        return 0
    count = 0
    targets = paths if paths is not None else [f for f in cache.iterdir() if f.is_file()]
    for f in targets:
        try:
            f.unlink()
            count += 1
        except OSError:
            pass
    return count


def _parse_puf_metadata(puf_path: Path) -> tuple[str, list[str]]:
    """Read firmware metadata from a PUF or ZIP firmware file.

    PUF files contain ~.package.ini with DeviceSelectionLogic lines.
    ZIP firmware files contain ~info.ini with Version= and Targets= lines.

    Returns (version, supported_models) where supported_models is a list
    of model strings.
    """
    version = ""
    models: list[str] = []

    try:
        with zipfile.ZipFile(puf_path, "r") as zf:
            names = zf.namelist()

            # Try PUF-style ~.package.ini first
            ini_names = [n for n in names if n.endswith(".package.ini")]
            if ini_names:
                ini_text = zf.read(ini_names[0]).decode("utf-8", errors="replace")

                for line in ini_text.splitlines():
                    line = line.strip()

                    # Version=3.003.0015.001
                    if line.lower().startswith("version=") and not version:
                        version = line.split("=", 1)[1].strip()

                    # DeviceSelectionLogic=model_is_one_of,TSW-570,TS-770,...
                    if "deviceselectionlogic" in line.lower() and "model_is_one_of" in line.lower():
                        parts = line.split("=", 1)
                        if len(parts) == 2:
                            tokens = parts[1].split(",")
                            for token in tokens[1:]:
                                m = token.strip()
                                if m and m.upper() not in [x.upper() for x in models]:
                                    models.append(m)

                return version, models

            # Try ZIP firmware-style ~info.ini (e.g. NVX devices)
            info_names = [n for n in names if n.lower().endswith("info.ini")]
            if info_names:
                ini_text = zf.read(info_names[0]).decode("utf-8", errors="replace")

                for line in ini_text.splitlines():
                    line = line.strip()
                    if line.startswith("//"):
                        continue

                    # Version=7.4.0255.22319
                    if line.lower().startswith("version=") and not version:
                        version = line.split("=", 1)[1].strip()

                    # Targets=DM-NVX-384,DM-NVX-384C,DM-NVX-385,DM-NVX-385C
                    if line.lower().startswith("targets="):
                        targets = line.split("=", 1)[1].strip()
                        for t in targets.split(","):
                            t = t.strip()
                            if t and t.upper() not in [x.upper() for x in models]:
                                models.append(t)

                return version, models

    except (zipfile.BadZipFile, OSError, KeyError):
        pass

    return version, models


def find_local_firmware(
    model: str, config: Config
) -> tuple[Path | None, str]:
    """Find a firmware file for the given model in local directories.

    Searches PUF files by reading the ~.package.ini inside each ZIP to
    check if the device model is listed in DeviceSelectionLogic. Falls
    back to filename-based matching if no INI is found.

    Searches the cache directory first, then the configured firmware_dir.
    Returns (path, version) or (None, '') if not found.
    """
    model_upper = model.upper()
    candidates: list[tuple[Path, str]] = []

    search_dirs = [_cache_dir(), Path(config.firmware_dir).expanduser()]

    for search_dir in search_dirs:
        if not search_dir.exists():
            continue
        for f in search_dir.iterdir():
            if not f.is_file() or f.suffix.lower() not in (".puf", ".zip"):
                continue
            # A firmware package is an archive; one that is not (a download
            # that was cut short, a renamed file) is never a candidate.
            if firmware_file_problem(f):
                continue

            # Try INI-based matching first (works for both PUF and ZIP firmware)
            version, supported = _parse_puf_metadata(f)
            if supported:
                if model_upper in [m.upper() for m in supported]:
                    candidates.append((f, version))
                continue

            # Fallback to filename pattern matching
            m = FW_PATTERN.match(f.name)
            if m and m.group(1).lower() == model.lower():
                candidates.append((f, m.group(2)))
                continue

            # Try ZIP firmware filename pattern
            m = FW_ZIP_PATTERN.match(f.name)
            if m and m.group(1).lower() == model.lower():
                candidates.append((f, m.group(2).split("_")[0]))

    if not candidates:
        return None, ""

    # Return the newest version
    candidates.sort(key=lambda x: _version_key(x[1]), reverse=True)
    return candidates[0]


@dataclass
class FirmwarePlan:
    """What to do about firmware on one device, and why.

    ``action`` is "install" (``path`` is the package to send), "current"
    (nothing to do) or "skip" (nothing can safely be done).
    """

    action: str
    detail: str
    path: Path | None = None
    version: str = ""


def locate_firmware(model: str, config: Config) -> tuple[Path | None, str, str]:
    """Find the newest package for ``model``, downloading it if need be.

    Returns (path, version, message).  Safe to call from several threads:
    the first caller downloads, the rest find the file it saved.
    """
    with _download_lock:
        path, version = find_local_firmware(model, config)
        message = "local"
        if not path:
            path, message = download_firmware_quiet(model, config)
            if path:
                version, _ = _parse_puf_metadata(path)
    if not path:
        return None, "", message
    problem = firmware_file_problem(path, model)
    if problem:
        return None, "", f"{path.name} {problem}"
    return path, version, message


def plan_firmware(
    model: str,
    current_version: str,
    config: Config,
    download: bool = True,
) -> FirmwarePlan:
    """Decide whether ``model`` at ``current_version`` should get new firmware.

    Firmware is only ever installed when both versions are known and the
    package is strictly newer.  "Cannot tell" always means leave it alone.
    With ``download=False`` nothing is fetched: the answer comes from local
    files and the firmware server's metadata (used by the dry run).
    """
    if not model:
        return FirmwarePlan("skip", "No model detected")
    if not is_version(current_version):
        return FirmwarePlan(
            "skip", "Installed version could not be read — firmware left alone")

    if download:
        path, version, message = locate_firmware(model, config)
    else:
        path, version = find_local_firmware(model, config)
        message = "No firmware available"
        if path:
            problem = firmware_file_problem(path, model)
            if problem:
                return FirmwarePlan("skip", f"{path.name} {problem}")
        elif config.firmware_server:
            info = query_firmware_server(model, config.firmware_server)
            if info and is_version(info.version):
                version = info.version
                message = "server"
            elif info:
                message = "Firmware server gave no usable version"
            else:
                message = "Model not found on firmware server"
        elif config.firmware_urls.get(model.upper()):
            return FirmwarePlan(
                "skip", "Not downloaded yet — would download and install if newer")

    if not path and not version:
        return FirmwarePlan("skip", message)
    if not is_version(version):
        name = path.name if path else "the package"
        return FirmwarePlan("skip", f"Cannot tell the version of {name} — not installed")

    cmp = version_compare(version, current_version)
    if cmp == 0:
        return FirmwarePlan("current", f"Already at v{version}", version=version)
    if cmp < 0:
        return FirmwarePlan(
            "current", f"Available v{version} is older than installed v{current_version}",
            version=version)
    return FirmwarePlan(
        "install", f"v{current_version} → v{version}", path=path, version=version)


def download_firmware(
    model: str,
    config: Config,
    console: Console,
) -> Path | None:
    """Download firmware for a model from the configured sources.

    Checks firmware server API first (if configured), then falls back to
    per-model firmware_urls.  Returns the local path or None on failure.
    """
    # Try firmware server API first
    offered = False
    if config.firmware_server:
        info = query_firmware_server(model, config.firmware_server)
        if info and info.download_url:
            offered = True
            console.print(f"[cyan][INFO][/cyan] Firmware server: {model} v{info.version}")
            result, _msg = download_from_server(info, console=console)
            if result:
                return result
            console.print("[yellow][WARN][/yellow] Server download failed, trying direct URL…")

    # Fall back to per-model direct URL
    source = config.firmware_urls.get(model.upper())
    if not source or not source.url:
        if not config.firmware_server:
            console.print(
                f"[yellow][WARN][/yellow] No download URL configured for {escape(model)}.\n"
                "  Add one to your config.yaml under firmware_urls\n"
                "  or set firmware_server for API-based downloads."
            )
        elif not offered:
            console.print(
                f"[yellow][WARN][/yellow] The firmware server has no firmware for "
                f"{escape(model.upper())}, or could not be reached."
            )
        return None

    console.print(f"Downloading firmware for {model}...")
    console.print(f"  URL:  {source.url}")

    try:
        with Progress(
            TextColumn("[bold]{task.description}"),
            BarColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
            console=console,
        ) as progress:
            task = progress.add_task(model, total=None)

            def _started(dest: Path, total: int | None) -> None:
                progress.update(task, description=dest.name, total=total)

            dest = _fetch_direct(model, source, on_start=_started,
                                 on_chunk=lambda n: progress.advance(task, n))
    except Exception as e:
        console.print(f"[red][FAIL][/red] {_download_error(e)}")
        return None

    console.print(f"[green][OK][/green] Downloaded: {dest}")
    return dest


def _content_disposition_name(resp: httpx.Response) -> str:
    """The file name a server suggested, or ''."""
    cd = resp.headers.get("content-disposition", "")
    if not cd:
        return ""
    # Try filename*= (RFC 5987) first, then filename=
    m = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')(.+?)(?:;|$)", cd)
    if not m:
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd)
    return unquote(m.group(1)).strip() if m else ""


def _fetch_direct(
    model: str,
    source: FirmwareSource,
    on_start: Callable[[Path, int | None], None] | None = None,
    on_chunk: Callable[[int], None] | None = None,
) -> Path:
    """Download a model's package from its configured URL into the cache."""
    cache = _cache_dir()
    cache.mkdir(parents=True, exist_ok=True)

    fallback = f"{model.lower()}_latest.puf"
    url_name = safe_firmware_name(
        unquote(source.url.split("?", 1)[0].rstrip("/").split("/")[-1]), fallback)

    def _dest(resp: httpx.Response) -> Path:
        return cache / safe_firmware_name(_content_disposition_name(resp), url_name)

    return _fetch(source.url, cache / url_name, headers=source.headers,
                  name_from_response=_dest, on_start=on_start, on_chunk=on_chunk)


def download_firmware_quiet(
    model: str,
    config: Config,
) -> tuple[Path | None, str]:
    """Download firmware for a model without console output.

    Used during provisioning to auto-download when no local file exists.
    Checks firmware server API first, then falls back to per-model URLs.
    Returns (local_path, status_message). The path is None on failure and
    the status message describes what happened.
    """
    # Try firmware server API first
    if config.firmware_server:
        info = query_firmware_server(model, config.firmware_server)
        if info and info.download_url:
            result, msg = download_from_server(info, console=None)
            if result:
                return result, msg
            return None, f"Server download failed: {msg}"
        elif info and not info.download_url:
            # Server knows about this model but has no download URL
            return None, "Server has no download URL for this model"

    # Fall back to per-model direct URL
    source = config.firmware_urls.get(model.upper())
    if not source or not source.url:
        if config.firmware_server:
            return None, "Model not found on firmware server"
        return None, "No firmware source configured"

    try:
        return _fetch_direct(model, source), "downloaded"
    except Exception as e:
        return None, _download_error(e)
