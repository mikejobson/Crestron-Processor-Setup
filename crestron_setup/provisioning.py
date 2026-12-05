"""Provisioning logic — 5-phase setup with animated progress tracking."""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from . import hostkeys
from .firmware import plan_firmware
from .models import (
    HOST_KEYS_FIRST_BOOT,
    CommonSettings,
    Config,
    Device,
    NetworkConfig,
    ResolvedProfile,
    UnknownProfileError,
    resolve_profile,
    validate_network,
)
from .ssh import (
    _port_open,
    CrestronError,
    CommandError,
    ConnectionLost,
    CrestronFirstBoot,
    CrestronSSH,
    PromptTimeout,
    LOGIN_OK,
    HostKeyChanged,
    HOST_KEY_CHANGED_TEXT,
    LOGIN_KEY_CHANGED,
    LOGIN_REFUSED,
    LOGIN_UNREACHABLE,
    probe_login,
    reply_error,
    sftp_upload,
)
from .timezones import timezone_label

PHASE_NAMES = [
    "Account Creation",
    "Public Key Upload",
    "Configure Processor",
    "Network Configuration",
    "Reboot",
    "Firmware Upload",
]


# Commands whose failure is reported but does not fail the run: a time sync
# needs the NTP server to be reachable from where the device sits today, and
# registering a key that is already registered is not a fault.
_BEST_EFFORT_VERBS = ("SNTP SYNC", "ADDPUBKEYTOUSER")

# Changing a web port restarts the web server before the prompt returns.
_SLOW_VERBS = ("WEBPORT", "SECUREWEBPORT")
_COMMAND_TIMEOUT = 30
_SLOW_COMMAND_TIMEOUT = 90


def _command_timeout(command: str) -> int:
    """How long to wait for the prompt after ``command``."""
    verb = command.split(None, 1)[0].upper() if command.strip() else ""
    return _SLOW_COMMAND_TIMEOUT if verb in _SLOW_VERBS else _COMMAND_TIMEOUT


def _is_best_effort(command: str) -> bool:
    return command.upper().startswith(_BEST_EFFORT_VERBS)


def _send_checked(ssh: CrestronSSH, command: str) -> str:
    """Send ``command`` and raise CommandError if the device rejects it."""
    reply = ssh.send_command(command, timeout=_command_timeout(command))
    if reply_error(reply):
        raise CommandError(command, reply)
    return reply


def _send_expecting_drop(ssh: CrestronSSH, command: str) -> bool:
    """Send a command that may cut the session, such as an address change.

    Returns True if the session is still usable afterwards.  A rejected
    command still raises CommandError.
    """
    try:
        reply = ssh.send_command(command, timeout=20)
    except (PromptTimeout, ConnectionLost, OSError):
        return False
    if reply_error(reply):
        raise CommandError(command, reply)
    return True


class PublicKeyError(Exception):
    """The configured public key exists but must not be put on a device."""


# The first word of an OpenSSH public-key line.
_PUBKEY_LINE_RE = re.compile(
    r"^(ssh-(?:rsa|dss|ed25519)|ecdsa-sha2-[A-Za-z0-9-]+"
    r"|sk-(?:ssh-ed25519|ecdsa-sha2-[A-Za-z0-9-]+)@openssh\.com)"
    r"[ \t]+([A-Za-z0-9+/]+={0,3})(?:[ \t]+(.*))?$")


def _pubkey_lines(text: str) -> list[re.Match]:
    found = []
    for line in text.splitlines():
        match = _PUBKEY_LINE_RE.match(line.strip())
        if match:
            try:
                base64.b64decode(match.group(2), validate=True)
            except ValueError:
                continue
            found.append(match)
    return found


def pubkey_problem(text: str) -> str | None:
    """Why ``text`` must not be uploaded as a public key, or None.

    The file is copied to the device and registered against the admin
    account, so the two mistakes that matter are refused: a private key
    (``id_rsa`` typed for ``id_rsa.pub``) and something that is not a key
    at all, such as a web server's error page.
    """
    if "PRIVATE KEY" in text:
        return "is a private key — use the matching .pub file"
    if not text.strip():
        return "is empty"
    if "BEGIN SSH2 PUBLIC KEY" in text or _pubkey_lines(text):
        return None
    return "does not contain an SSH public key"


def pubkey_summary(path: Path) -> str:
    """Key type, fingerprint and comment of the first key in ``path``.

    Shown where the key is uploaded so the operator can see whose key is
    being given administrator access.  Empty if it cannot be worked out.
    """
    try:
        lines = _pubkey_lines(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""
    if not lines:
        return ""
    keytype, blob, comment = lines[0].groups()
    digest = hashlib.sha256(base64.b64decode(blob)).digest()
    summary = f"{keytype} SHA256:{base64.b64encode(digest).decode().rstrip('=')}"
    if comment:
        summary += f" {comment.strip()}"
    if len(lines) > 1:
        summary += f" (+{len(lines) - 1} more)"
    return summary


def _resolve_pubkey(pubkey_file: str) -> Path | None:
    """Resolve a pubkey source (local path or URL) to a local file path.

    If pubkey_file is an https URL, downloads the content to a temp file
    and returns that path. Otherwise treats it as a local path.

    Returns None if there is no key to be had (no such file, or the URL
    did not answer).  Raises PublicKeyError when there is one but it must
    not be used: a private key, something that is not a key, or a URL
    fetched without TLS — whoever can alter that reply chooses who gets
    administrator access to the device.
    """
    parsed = urlparse(pubkey_file)
    if parsed.scheme == "http":
        raise PublicKeyError(
            "The public key URL uses plain http, so the key could be swapped "
            "on the way — use https or a local file")
    if parsed.scheme == "https":
        try:
            import httpx

            resp = httpx.get(pubkey_file, timeout=15, follow_redirects=True)
            resp.raise_for_status()
            content = resp.text.strip()
        except Exception:
            return None
        if not content:
            return None
        problem = pubkey_problem(content)
        keys = _pubkey_lines(content)
        if problem or not keys:
            raise PublicKeyError(
                "The public key URL " + (problem or "does not contain an SSH public key"))
        # Use first key line if multiple are returned (e.g. GitHub .keys)
        first_key = keys[0].group(0)
        # Write to a named temp file that persists for the session
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".pub", prefix="crestron_key_", delete=False
        )
        tmp.write(first_key + "\n")
        tmp.close()
        return Path(tmp.name)

    path = Path(pubkey_file).expanduser()
    if not path.is_file():
        return None
    try:
        # A key file is a few hundred bytes; anything huge is not one.
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(256 * 1024)
    except OSError as exc:
        raise PublicKeyError(
            f"The public key file {path.name} cannot be read: "
            f"{exc.strerror or exc}") from exc
    problem = pubkey_problem(text)
    if problem:
        raise PublicKeyError(f"The public key file {path.name} {problem}")
    return path


def _pubkey_label(path: Path) -> str:
    summary = pubkey_summary(path)
    return f"{path.name} ({summary})" if summary else path.name


_QUIET_LOGGERS = ("paramiko", "paramiko.transport", "cryptography")
_quiet_lock = threading.Lock()
_quiet_depth = 0
_quiet_saved: tuple[dict[str, int], object] | None = None


@contextmanager
def _quiet_ssh():
    """Suppress paramiko/cryptography/ssh logging and stderr noise.

    Safe to nest and to use from several threads at once.  The log levels
    and ``sys.stderr`` are process-wide, so they are changed when the first
    user enters and put back when the last one leaves.  Saving and
    restoring them per call, as this once did, let two overlapping calls
    restore each other's replacement and leave stderr discarded for the
    rest of the run.
    """
    global _quiet_depth, _quiet_saved
    with _quiet_lock:
        if _quiet_depth == 0:
            levels = {name: logging.getLogger(name).level for name in _QUIET_LOGGERS}
            _quiet_saved = (levels, sys.stderr)
            for name in _QUIET_LOGGERS:
                logging.getLogger(name).setLevel(logging.CRITICAL)
            sys.stderr = io.StringIO()
        _quiet_depth += 1
    try:
        yield
    finally:
        with _quiet_lock:
            _quiet_depth -= 1
            if _quiet_depth == 0 and _quiet_saved is not None:
                levels, stderr = _quiet_saved
                _quiet_saved = None
                sys.stderr = stderr  # type: ignore[assignment]
                for name, level in levels.items():
                    logging.getLogger(name).setLevel(level)


class _NullLive:
    """No-op replacement for rich.live.Live used in headless/parallel mode."""

    def update(self, _renderable=None) -> None:
        pass

    def __enter__(self) -> _NullLive:
        return self

    def __exit__(self, *_args: object) -> None:
        pass


class _StepTracker:
    """Tracks and renders provisioning step progress with animated spinners."""

    def __init__(self, device_label: str, phases: list[str]):
        self.device_label = device_label
        self.phases = phases
        self.statuses: list[str] = ["pending"] * len(phases)
        self.details: list[str] = [""] * len(phases)
        self._panel_title = f"Provisioning {self.device_label}"
        # Persist one spinner so the animation frame advances across renders
        self._spinner = Spinner("dots", style="cyan")

    def start(self, index: int, detail: str = "") -> None:
        self.statuses[index] = "active"
        self.details[index] = detail

    def ok(self, index: int, detail: str = "") -> None:
        self.statuses[index] = "ok"
        if detail:
            self.details[index] = detail

    def fail(self, index: int, detail: str = "") -> None:
        self.statuses[index] = "fail"
        if detail:
            self.details[index] = detail

    def skip(self, index: int, detail: str = "skipped") -> None:
        self.statuses[index] = "skip"
        self.details[index] = detail

    def render_static(self) -> Table:
        """Render the step list without spinners (for final display)."""
        return self._build_table(animated=False)

    def _build_table(self, animated: bool = True) -> Table:
        table = Table.grid(padding=(0, 1))
        table.add_column(width=3)
        table.add_column(width=3)
        table.add_column()

        for i, phase in enumerate(self.phases):
            status = self.statuses[i]
            detail = self.details[i]
            num = f"{i + 1}."
            # Details carry device replies and exception text: never markup.
            detail_suffix = f"  [dim]{escape(detail)}[/dim]" if detail else ""

            if status == "active":
                icon: object = self._spinner if animated else "●"
                label: object = Text.from_markup(
                    f"[bold cyan]{phase}[/bold cyan]{detail_suffix}"
                )
            elif status == "ok":
                icon = Text.from_markup("[green]✓[/green]")
                label = Text.from_markup(f"{phase}{detail_suffix}")
            elif status == "fail":
                icon = Text.from_markup("[red]✗[/red]")
                label = Text.from_markup(f"[red]{phase}[/red]{detail_suffix}")
            elif status == "skip":
                icon = Text.from_markup("[dim]–[/dim]")
                label = Text.from_markup(f"[dim]{phase}{detail_suffix}[/dim]")
            else:
                icon = Text.from_markup("[dim]○[/dim]")
                label = Text.from_markup(f"[dim]{phase}[/dim]")

            table.add_row(icon, num, label)

        return table

    def __rich__(self) -> Panel:
        return Panel(
            self._build_table(animated=True),
            title=f"[bold]{self._panel_title}[/bold]",
            border_style="cyan",
            padding=(1, 2),
        )


def _clear() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def provision_device(
    device: Device,
    username: str,
    password: str,
    config: Config,
    console: Console,
    skip_firmware: bool | None = None,
    skip_reboot: bool = False,
    headless: bool = False,
    tracker: _StepTracker | None = None,
    dry_run: bool = False,
    profile_name: str | None = None,
) -> bool | tuple[bool, _StepTracker, dict[str, str]]:
    """Run all provisioning phases against a single device.

    Firmware is opt-in: with ``skip_firmware`` left as None the firmware
    phase runs only when ``config.install_firmware`` is on.

    When dry_run=True, connects read-only to show what would change.
    When headless=True, returns (success, tracker, results) without displaying.
    Otherwise returns True/False and shows results on console.
    """
    host = device.ip or device.hostname
    if tracker is None:
        tracker = _StepTracker(host, list(PHASE_NAMES))
    if dry_run:
        tracker._panel_title = f"Provision (Dry Run) — {tracker.device_label}"
    results: dict[str, str] = {"host": host, "username": username}
    if profile_name:
        results["profile"] = profile_name

    try:
        resolved = resolve_profile(profile_name, config)
    except UnknownProfileError as exc:
        # Never fall back to the defaults: the profile was there to keep
        # some of them off this device.
        tracker.fail(0, f"{exc} — nothing was sent")
        results["profile_error"] = str(exc)
        if headless:
            return False, tracker, results
        _clear()
        console.print(Panel(tracker.render_static(), border_style="red",
                            title="[bold red]Not started[/bold red]", padding=(1, 2)))
        console.print(f"[red][FAIL][/red] {escape(str(exc))}")
        return False
    if skip_firmware is None:
        skip_firmware = not config.install_firmware

    # Network settings are checked before the device is contacted at all:
    # a run must not create an account and change settings only to stop at
    # an address it could have rejected up front.
    net_problems = validate_network(device.network) if device.network else []
    if net_problems:
        tracker.fail(3, net_problems[0])
        results["network_problems"] = "\n".join(net_problems)
        if headless:
            return False, tracker, results
        _clear()
        if dry_run:
            _show_dry_run_results(console, tracker, results, False, resolved.config,
                                  resolved=resolved)
        else:
            _show_results(console, tracker, results, False, resolved.config,
                          resolved=resolved)
        return False

    if headless:
        success = _run_provisioning(
            host, device, username, password, resolved.config, console,
            tracker, results, skip_firmware, skip_reboot,
            headless=True, dry_run=dry_run,
            resolved=resolved,
        )
        return success, tracker, results

    _clear()
    success = _run_provisioning(
        host, device, username, password, resolved.config, console,
        tracker, results, skip_firmware, skip_reboot,
        dry_run=dry_run,
        resolved=resolved,
    )
    if dry_run:
        _show_dry_run_results(console, tracker, results, success, resolved.config,
                              resolved=resolved)
    else:
        _show_results(console, tracker, results, success, resolved.config,
                      resolved=resolved)
    return success


def _run_provisioning(
    host: str,
    device: Device,
    username: str,
    password: str,
    config: Config,
    console: Console,
    tracker: _StepTracker,
    results: dict[str, str],
    skip_firmware: bool,
    skip_reboot: bool,
    headless: bool = False,
    dry_run: bool = False,
    resolved: ResolvedProfile | None = None,
) -> bool:
    """Execute all phases inside a Live display. Returns True on success."""
    try:
        pubkey_path = _resolve_pubkey(config.pubkey_file)
    except PublicKeyError as exc:
        # Decided before the device is contacted, like a bad address.
        tracker.fail(1, f"{exc} — nothing was sent")
        results["pubkey_error"] = str(exc)
        return False
    # Track whether we downloaded the key (needs cleanup)
    _is_temp_key = pubkey_path is not None and str(pubkey_path).startswith(
        tempfile.gettempdir()
    )

    try:
        if dry_run:
            return _run_dry_run_inner(
                host, device, username, password, config, console,
                tracker, results, skip_firmware, skip_reboot, pubkey_path,
                headless=headless, resolved=resolved,
            )
        return _run_provisioning_inner(
            host, device, username, password, config, console,
            tracker, results, skip_firmware, skip_reboot, pubkey_path,
            headless=headless, resolved=resolved,
        )
    finally:
        if _is_temp_key and pubkey_path and pubkey_path.exists():
            pubkey_path.unlink()


def _run_provisioning_inner(
    host: str,
    device: Device,
    username: str,
    password: str,
    config: Config,
    console: Console,
    tracker: _StepTracker,
    results: dict[str, str],
    skip_firmware: bool,
    skip_reboot: bool,
    pubkey_path: Path | None,
    headless: bool = False,
    resolved: ResolvedProfile | None = None,
) -> bool:
    """Execute all phases inside a Live display. Returns True on success."""
    model_name = ""
    current_puf_version = ""

    live_cm: Live | _NullLive = _NullLive() if headless else Live(tracker, console=console, refresh_per_second=10)
    with live_cm as live:

        # ── Phase 1: Account Creation ──────────────────────────────────
        tracker.start(0, "Checking credentials…")
        live.update(tracker)

        account = _establish_account(host, device, username, password, config)
        if account.ok:
            tracker.ok(0, account.detail)
        else:
            tracker.fail(0, account.detail)
            live.update(tracker)
            time.sleep(2)
            return False
        live.update(tracker)
        time.sleep(2)  # Let processor settle

        # ── Phase 2: Upload Public Key ─────────────────────────────────
        tracker.start(1, "Uploading…")
        live.update(tracker)

        if not pubkey_path:
            tracker.skip(1, "Key not found")
        else:
            if sftp_upload(host, username, password, str(pubkey_path), "/user", use_key_auth=config.ssh_key_auth):
                tracker.ok(1, _pubkey_label(pubkey_path))
            else:
                tracker.fail(1, "Upload failed")
                live.update(tracker)
                time.sleep(2)
                return False
        live.update(tracker)

        # ── Phase 3: Configure Processor ───────────────────────────────
        tracker.start(2, "Connecting…")
        live.update(tracker)

        now = datetime.now()
        current_time = now.strftime("%H:%M:%S")
        current_date = now.strftime("%m-%d-%Y")

        commands: list[tuple[str, str]] = []
        skipped = resolved.skipped if resolved else set()
        pubkey_basename = pubkey_path.name if pubkey_path else ""
        if pubkey_basename and "pubkey_file" not in skipped:
            commands.append((
                f"ADDPUBKEYTOUSER -N:{username} -K:{pubkey_basename}",
                "Registering public key",
            ))

        # Build standard commands, skipping any excluded by the profile
        _standard_commands: list[tuple[str, str, str]] = [
            (f"TIMEZONE {config.timezone}", "Setting timezone", "timezone"),
            (f"TIMEDATE {current_time} {current_date}", "Setting date/time", ""),
            (f"SNTP SERVER:{config.ntp_server}", "Configuring NTP", "ntp_server"),
            ("SNTP SYNC", "Syncing time", ""),
            (f"WEBPORT {config.web_port}", "Setting web port", "web_port"),
            (f"SECUREWEBPORT {config.secure_web_port}", "Setting secure web port", "secure_web_port"),
            (f"SETUSERLOGINATTEMPTS {config.user_login_attempts}", "Login attempts", "user_login_attempts"),
            (f"SETUSERLOCKOUTTIME {config.user_lockout_time}", "Lockout time", "user_lockout_time"),
            (f"SETLOGINATTEMPTS {config.login_attempts}", "Console login attempts", "login_attempts"),
            (f"SETLOCKOUTTIME {config.lockout_time}", "Console lockout time", "lockout_time"),
            (f"FIPSMODE {config.fips_mode}", "Setting FIPS mode", "fips_mode"),
        ]
        for cmd, desc, field_name in _standard_commands:
            if field_name and field_name in skipped:
                continue
            commands.append((cmd, desc))

        # Append extra commands from profile
        if resolved and resolved.extra_commands:
            for ec in resolved.extra_commands:
                label = ec.label or ec.command
                commands.append((ec.command, label))

        rejected: list[str] = []
        warnings: list[str] = []
        try:
            with CrestronSSH(host, username, password, use_key_auth=config.ssh_key_auth) as ssh:
                model_name = ssh.model
                results["model"] = model_name

                for i, (cmd, desc) in enumerate(commands):
                    tracker.details[2] = f"{desc} ({i + 1}/{len(commands)})"
                    live.update(tracker)
                    reply = ssh.send_command(cmd, timeout=_command_timeout(cmd))
                    error = reply_error(reply)
                    if not error:
                        continue
                    # The device is still at its prompt, so the remaining
                    # settings are sent; the run is failed at the end.
                    note = f"{cmd.split(None, 1)[0]}: {error}"
                    (warnings if _is_best_effort(cmd) else rejected).append(note)

                tracker.details[2] = "Reading version info…"
                live.update(tracker)
                ver_output = ssh.send_command("VER -V", timeout=20)

                for line in ver_output.splitlines():
                    if "PUF:" in line.upper() and "PUFEXEC" not in line.upper():
                        m = re.search(r"PUF:\s*([\d.]+)", line, re.IGNORECASE)
                        if m:
                            current_puf_version = m.group(1)
                            break

        except Exception as e:
            tracker.fail(2, str(e))
            live.update(tracker)
            time.sleep(2)
            return False

        if model_name:
            device.model = model_name
        if warnings:
            results["warnings"] = "\n".join(warnings)
        if rejected:
            # Stop here: rebooting or changing the address on top of a
            # half-applied configuration only hides what went wrong.
            results["rejected_commands"] = "\n".join(rejected)
            tracker.fail(
                2,
                f"{len(rejected)} of {len(commands)} rejected — {rejected[0]}",
            )
            live.update(tracker)
            time.sleep(2)
            return False

        applied = len(commands) - len(warnings)
        detail = f"{applied} settings applied"
        if warnings:
            detail += f", {len(warnings)} warning(s)"
        if model_name:
            detail = f"{model_name} — {detail}"
        if resolved and resolved.name != "default":
            detail += f" (profile: {resolved.name})"
        tracker.ok(2, detail)
        results["puf_version"] = current_puf_version
        live.update(tracker)

        # ── Phase 4: Network Configuration ─────────────────────────────
        net = device.network
        if not net:
            tracker.skip(3, "No changes requested")
            live.update(tracker)
        else:
            tracker.start(3, "Checking the new address…" if net.mode == "static"
                          else "Enabling DHCP…")
            live.update(tracker)
            try:
                moved_to = _apply_network(
                    host, username, password, net, config, tracker, live, results)
            except Exception as e:
                tracker.fail(3, str(e))
                live.update(tracker)
                time.sleep(2)
                return False
            if moved_to:
                host = moved_to
            live.update(tracker)

        # ── Phase 5: Reboot ────────────────────────────────────────────
        if skip_reboot:
            tracker.skip(4)
            live.update(tracker)
        else:
            tracker.start(4, "Sending reboot command…")
            live.update(tracker)

            try:
                with _quiet_ssh():
                    _send_restart_command(host, username, password, "REBOOT",
                                          use_key_auth=config.ssh_key_auth)
            except Exception as e:
                # Not sent means not rebooting: waiting would only end in a
                # misleading "back online".
                tracker.fail(4, f"Reboot not sent: {e}")
                live.update(tracker)
                time.sleep(2)
                return False

            if not _await_restart(host, username, password, tracker, 4, live,
                                  use_key_auth=config.ssh_key_auth):
                return False
            live.update(tracker)

        # ── Phase 6: Firmware Upload ───────────────────────────────────
        if skip_firmware:
            tracker.skip(5, FIRMWARE_NOT_REQUESTED)
            live.update(tracker)
        else:
            tracker.start(5, "Checking firmware…")
            live.update(tracker)

            plan = plan_firmware(model_name, current_puf_version, config)
            if plan.action == "skip":
                tracker.skip(5, plan.detail)
            elif plan.action == "current":
                tracker.ok(5, plan.detail)
            else:
                tracker.details[5] = f"Uploading {plan.path.name}…"  # type: ignore[union-attr]
                live.update(tracker)
                with _quiet_ssh():
                    installed, detail = install_firmware(
                        host, username, password, plan.path,  # type: ignore[arg-type]
                        use_key_auth=config.ssh_key_auth)
                if installed:
                    tracker.ok(5, f"{plan.detail} — {detail}")
                    results["firmware"] = plan.version
                else:
                    tracker.fail(5, detail)
            live.update(tracker)

        # Brief pause so user sees the completed tracker
        time.sleep(1)

    return all(s in ("ok", "skip") for s in tracker.statuses)


def _run_dry_run_inner(
    host: str,
    device: Device,
    username: str,
    password: str,
    config: Config,
    console: Console,
    tracker: _StepTracker,
    results: dict[str, str],
    skip_firmware: bool,
    skip_reboot: bool,
    pubkey_path: Path | None,
    headless: bool = False,
    resolved: ResolvedProfile | None = None,
) -> bool:
    """Execute a dry run: connect read-only, collect planned changes."""
    planned_commands: list[str] = []
    planned_uploads: list[str] = []
    current_puf_version = ""
    model_name = ""

    live_cm: Live | _NullLive = (
        _NullLive() if headless
        else Live(tracker, console=console, refresh_per_second=10)
    )
    with live_cm as live:

        # ── Phase 1: Check Connectivity ────────────────────────────────
        tracker.start(0, "Checking connectivity…")
        live.update(tracker)

        login = LOGIN_UNREACHABLE
        if not device.is_first_boot:
            with _quiet_ssh():
                login = _login_state(host, username, password,
                                     use_key_auth=config.ssh_key_auth)
            if login == LOGIN_REFUSED and _is_first_boot(host, device, config):
                device.is_first_boot = True
        login_ok = login == LOGIN_OK

        if device.is_first_boot:
            tracker.skip(
                0,
                "First boot — account creation required before dry run",
            )
            for i in range(1, len(PHASE_NAMES)):
                tracker.skip(i)
            live.update(tracker)
            time.sleep(1)

            results["first_boot_skip"] = "true"
            return True
        elif login_ok:
            tracker.ok(0, f"Login OK as '{username}'")
        else:
            tracker.fail(0, _login_failure(login, username))
            live.update(tracker)
            time.sleep(2)
            return False
        live.update(tracker)

        # ── Phase 2: Verify Public Key ─────────────────────────────────
        tracker.start(1, "Checking key…")
        live.update(tracker)

        if not pubkey_path:
            tracker.skip(1, "Key not found — would skip")
        else:
            tracker.ok(1, f"Would upload {_pubkey_label(pubkey_path)} → /user/")
            planned_uploads.append(f"{pubkey_path.name} → /user/{pubkey_path.name}")
        live.update(tracker)

        # ── Phase 3: Review Configuration ──────────────────────────────
        tracker.start(2, "Reading current config…")
        live.update(tracker)

        now = datetime.now()
        skipped = resolved.skipped if resolved else set()
        pubkey_basename = pubkey_path.name if pubkey_path else ""
        if pubkey_basename and "pubkey_file" not in skipped:
            planned_commands.append(
                f"ADDPUBKEYTOUSER -N:{username} -K:{pubkey_basename}"
            )

        # Build standard commands, respecting profile skips
        _standard_dry: list[tuple[str, str]] = [
            (f"TIMEZONE {config.timezone}", "timezone"),
            (f"TIMEDATE {now.strftime('%H:%M:%S')} {now.strftime('%m-%d-%Y')}", ""),
            (f"SNTP SERVER:{config.ntp_server}", "ntp_server"),
            ("SNTP SYNC", ""),
            (f"WEBPORT {config.web_port}", "web_port"),
            (f"SECUREWEBPORT {config.secure_web_port}", "secure_web_port"),
            (f"SETUSERLOGINATTEMPTS {config.user_login_attempts}", "user_login_attempts"),
            (f"SETUSERLOCKOUTTIME {config.user_lockout_time}", "user_lockout_time"),
            (f"SETLOGINATTEMPTS {config.login_attempts}", "login_attempts"),
            (f"SETLOCKOUTTIME {config.lockout_time}", "lockout_time"),
            (f"FIPSMODE {config.fips_mode}", "fips_mode"),
        ]
        for cmd, field_name in _standard_dry:
            if field_name and field_name in skipped:
                continue
            planned_commands.append(cmd)

        # Extra commands from profile
        if resolved and resolved.extra_commands:
            for ec in resolved.extra_commands:
                planned_commands.append(ec.command)
        cmd_count = len(planned_commands)

        # Connect read-only to gather current state
        if not device.is_first_boot and login_ok:
            try:
                with _quiet_ssh():
                    with CrestronSSH(host, username, password, use_key_auth=config.ssh_key_auth) as ssh:
                        model_name = ssh.model
                        results["model"] = model_name

                        tracker.details[2] = "Reading version…"
                        live.update(tracker)
                        ver_output = ssh.send_command("VER -V", timeout=20)

                        for line in ver_output.splitlines():
                            if (
                                "PUF:" in line.upper()
                                and "PUFEXEC" not in line.upper()
                            ):
                                m = re.search(
                                    r"PUF:\s*([\d.]+)", line, re.IGNORECASE
                                )
                                if m:
                                    current_puf_version = m.group(1)
                                    break

                        # Read current settings for comparison
                        read_cmds = [
                            ("TIMEZONE", "timezone"),
                            ("SNTP", "sntp"),
                            ("WEBPORT", "web_port"),
                            ("SECUREWEBPORT", "secure_web_port"),
                            ("HOSTNAME", "hostname"),
                            ("FIPSMODE", "fips_mode"),
                            ("SETUSERLOGINATTEMPTS", "user_login_attempts"),
                            ("SETUSERLOCKOUTTIME", "user_lockout_time"),
                            ("SETLOGINATTEMPTS", "login_attempts"),
                            ("SETLOCKOUTTIME", "lockout_time"),
                        ]
                        current_values: dict[str, str] = {}
                        for i, (cmd, key) in enumerate(read_cmds):
                            tracker.details[2] = (
                                f"Reading settings… ({i + 1}/{len(read_cmds)})"
                            )
                            live.update(tracker)
                            try:
                                resp = ssh.send_command(cmd, timeout=10)
                                current_values[key] = resp.strip()
                            except Exception:
                                current_values[key] = ""

                        results["current_values"] = "\n".join(
                            f"{k}={v}" for k, v in current_values.items()
                        )

                        tracker.details[2] = "Reading network config…"
                        live.update(tracker)
                        ip_output = ssh.send_command("IPCONFIG /ALL", timeout=10)
                        results["current_ipconfig"] = ip_output

                detail = f"{cmd_count} commands planned"
                if model_name:
                    device.model = model_name
                    detail = f"{model_name} — {detail}"
                if resolved and resolved.name != "default":
                    detail += f" (profile: {resolved.name})"
                tracker.ok(2, detail)
                results["puf_version"] = current_puf_version
            except Exception as e:
                tracker.fail(2, f"Cannot read config: {e}")
                live.update(tracker)
                time.sleep(2)
                return False
        else:
            tracker.ok(2, f"{cmd_count} commands planned")
        live.update(tracker)

        # ── Phase 4: Review Network ────────────────────────────────────
        net = device.network
        if not net:
            tracker.skip(3, "No changes requested")
        else:
            planned_commands += [cmd for cmd, _desc in network_commands(net)]
            if net.mode == "dhcp":
                detail = "Would enable DHCP"
                if net.hostname:
                    detail += f" — hostname: {net.hostname}"
            else:
                detail = f"Would set static IP {net.ip_address}/{net.subnet_mask}"
                if _address_in_use(net.ip_address, host):
                    detail += " — WARNING: that address already answers a ping"
                    results["network_warning"] = (
                        f"{net.ip_address} already answers on the network. "
                        "Provisioning will refuse to assign it.")
            tracker.ok(3, detail)
        live.update(tracker)

        # ── Phase 5: Reboot ────────────────────────────────────────────
        if skip_reboot:
            tracker.skip(4)
        else:
            planned_commands.append("REBOOT")
            tracker.ok(4, "Would reboot and wait for reconnect")
        live.update(tracker)

        # ── Phase 6: Firmware ──────────────────────────────────────────
        if skip_firmware:
            tracker.skip(5, FIRMWARE_NOT_REQUESTED)
        else:
            tracker.start(5, "Checking firmware…")
            live.update(tracker)

            # Nothing is downloaded on a dry run.
            plan = plan_firmware(model_name or device.model, current_puf_version,
                                 config, download=False)
            if plan.action == "skip":
                tracker.skip(5, plan.detail)
            elif plan.action == "current":
                tracker.ok(5, plan.detail)
            else:
                name = plan.path.name if plan.path else f"v{plan.version} (to download)"
                tracker.ok(5, f"Would install {plan.detail}")
                planned_uploads.append(f"{name} → /firmware/")
                planned_commands.append("PUF")
        live.update(tracker)

        time.sleep(1)

    results["planned_commands"] = "\n".join(planned_commands)
    results["planned_uploads"] = "\n".join(planned_uploads)

    return all(s in ("ok", "skip") for s in tracker.statuses)


def _show_results(
    console: Console,
    tracker: _StepTracker,
    results: dict[str, str],
    success: bool,
    config: Config,
    resolved: ResolvedProfile | None = None,
) -> None:
    """Clear screen and display a results summary panel."""
    _clear()

    if success:
        title = "[bold green]Provisioning Complete[/bold green]"
        border = "green"
    else:
        title = "[bold red]Provisioning Failed[/bold red]"
        border = "red"

    console.print(
        Panel(
            tracker.render_static(),
            title=title,
            border_style=border,
            padding=(1, 2),
        )
    )
    console.print()

    for key, heading, style in (
        ("rejected_commands", "Rejected by the device", "red"),
        ("warnings", "Warnings", "yellow"),
    ):
        if results.get(key):
            console.print(f"[bold {style}]{heading}:[/bold {style}]")
            for line in results[key].splitlines():
                console.print(f"  • {escape(line)}")
            console.print()

    if success:
        info = Table.grid(padding=(0, 2))
        info.add_column(style="bold")
        info.add_column()

        host = results.get("host", "")
        model = results.get("model", "")
        info.add_row("Device:", f"{model} @ {host}" if model else host)
        info.add_row("Account:", results.get("username", ""))
        if resolved and resolved.name != "default":
            info.add_row("Profile:", resolved.name)
        info.add_row("Timezone:", timezone_label(config.timezone))
        info.add_row("NTP Server:", config.ntp_server)
        info.add_row("Web Port:", str(config.web_port))
        info.add_row("Secure Port:", str(config.secure_web_port))
        info.add_row("FIPS Mode:", config.fips_mode)
        if results.get("puf_version"):
            info.add_row("PUF Version:", results["puf_version"])
        if results.get("firmware"):
            info.add_row("Firmware:", results["firmware"])
        if results.get("ip_config"):
            console.print(info)
            console.print()
            console.print("[bold]Network Configuration:[/bold]")
            console.print(escape(results["ip_config"]))
        else:
            console.print(info)
        console.print()


def _compare_setting(current_response: str, planned_value: str,
                     compare_type: str) -> bool:
    """Smart comparison between a Crestron CLI response and a planned value.

    The CLI returns verbose human-readable strings (e.g., "Lockout timeout:
    1 minute") while config values are terse (e.g., "1m"). This function
    extracts the meaningful value from the response and compares it against
    the planned setting.
    """
    curr = current_response.strip().lower()
    plan = planned_value.strip().lower()
    if not curr:
        return False

    if compare_type == "port":
        # "Webserver port =  8080" or "Secure(SSL) Webserver port =  8443"
        m = re.search(r"(\d+)", curr)
        return m is not None and m.group(1) == plan

    if compare_type == "number":
        # "Maximum user login attempts allowed: 5" or "Maximum attempts allowed: 20"
        m = re.search(r"(\d+)\s*$", curr)
        if not m:
            # Try to find the number after a colon
            m = re.search(r":\s*(\d+)", curr)
        return m is not None and m.group(1) == plan

    if compare_type == "fips":
        # "FIPS mode: Disabled" → OFF, "FIPS mode: Enabled" → ON
        if "disabled" in curr or "off" in curr:
            return plan == "off"
        if "enabled" in curr or "on" in curr:
            return plan == "on"
        return plan in curr

    if compare_type == "duration":
        # "Lockout timeout: 1 minute" → "1m", "5 minutes" → "5m"
        # "Lockout timeout: 2 hours" → "2h"
        # Extract number and unit from response
        m = re.search(r"(\d+)\s*(minute|hour|min|hr)", curr)
        if m:
            num = m.group(1)
            unit = m.group(2)
            if unit.startswith("minute") or unit.startswith("min"):
                return plan == f"{num}m"
            if unit.startswith("hour") or unit.startswith("hr"):
                return plan == f"{num}h"
        # Fallback: check if planned value appears literally
        return plan in curr

    if compare_type == "sntp":
        # SNTP response is multi-line; check if the server address appears
        return plan in curr

    if compare_type == "timezone":
        # Timezone response may say "Daylight Time" while our label says
        # "Standard Time" depending on DST.  They represent the same zone.
        # Compare the timezone family name (before Daylight/Standard).
        curr_family = re.sub(
            r"\s*(daylight|standard)\s*time.*", "", curr
        ).strip()
        plan_family = re.sub(
            r"\s*(daylight|standard)\s*time.*", "", plan
        ).strip()
        if curr_family and plan_family:
            return curr_family == plan_family
        # Fallback: direct substring match
        return plan in curr

    # Default: substring match
    return plan in curr or curr == plan


def _show_dry_run_results(
    console: Console,
    tracker: _StepTracker,
    results: dict[str, str],
    success: bool,
    config: Config,
    resolved: ResolvedProfile | None = None,
) -> None:
    """Display dry-run summary showing current vs planned configuration."""
    _clear()

    title = "[bold cyan]Provision (Dry Run) Complete[/bold cyan]"
    border = "cyan"
    if not success:
        title = "[bold red]Provision (Dry Run) Failed[/bold red]"
        border = "red"

    console.print(
        Panel(
            tracker.render_static(),
            title=title,
            border_style=border,
            padding=(1, 2),
        )
    )
    console.print()
    fips_sent = not (resolved and "fips_mode" in resolved.skipped)
    if fips_sent and str(config.fips_mode).upper() == "ON":
        console.print(
            "[yellow][WARN][/yellow] This run would send FIPSMODE ON. The device "
            "command reference documents only FIPSMODE OFF (and RESTORE to enable "
            "FIPS mode); if the device rejects it, the run fails at Configure.\n"
        )

    # Device info
    info = Table.grid(padding=(0, 2))
    info.add_column(style="bold")
    info.add_column()

    host = results.get("host", "")
    model = results.get("model", "")
    info.add_row("Device:", f"{model} @ {host}" if model else host)
    info.add_row("Account:", results.get("username", ""))
    if resolved and resolved.name != "default":
        info.add_row("Profile:", resolved.name)
    if results.get("puf_version"):
        info.add_row("Current PUF:", results["puf_version"])
    console.print(info)
    console.print()

    # First-boot devices can't be dry-run — need account creation first
    if results.get("first_boot_skip"):
        console.print(
            "[yellow][WARN][/yellow] This device is in first-boot mode. "
            "An admin account must be created before a dry run can read "
            "the current configuration.\n"
            "Run [bold]Provision[/bold] first to create the account, then "
            "use [bold]Provision (Dry Run)[/bold] to preview further changes."
        )
        console.print()
        console.print("[dim]No changes were made to the device.[/dim]")
        console.print()
        return

    # Parse current values read from device
    current_values: dict[str, str] = {}
    raw_cv = results.get("current_values", "")
    if raw_cv:
        for line in raw_cv.split("\n"):
            if "=" in line:
                k, v = line.split("=", 1)
                current_values[k] = v

    # Build configuration diff table with smart comparison
    skipped = resolved.skipped if resolved else set()
    diff_rows: list[tuple[str, str, str, str, str]] = [
        ("Timezone", current_values.get("timezone", ""),
         timezone_label(config.timezone), "timezone", "timezone"),
        ("NTP Server", current_values.get("sntp", ""),
         config.ntp_server, "sntp", "ntp_server"),
        ("Web Port", current_values.get("web_port", ""),
         str(config.web_port), "port", "web_port"),
        ("Secure Web Port", current_values.get("secure_web_port", ""),
         str(config.secure_web_port), "port", "secure_web_port"),
        ("FIPS Mode", current_values.get("fips_mode", ""),
         config.fips_mode, "fips", "fips_mode"),
        ("User Login Attempts", current_values.get("user_login_attempts", ""),
         str(config.user_login_attempts), "number", "user_login_attempts"),
        ("User Lockout Time", current_values.get("user_lockout_time", ""),
         config.user_lockout_time, "duration", "user_lockout_time"),
        ("Console Login Attempts", current_values.get("login_attempts", ""),
         str(config.login_attempts), "number", "login_attempts"),
        ("Console Lockout Time", current_values.get("lockout_time", ""),
         config.lockout_time, "duration", "lockout_time"),
    ]

    if current_values:
        diff_table = Table(
            title="Configuration Changes",
            border_style="cyan",
            show_lines=False,
        )
        diff_table.add_column("Setting", style="bold")
        diff_table.add_column("Current")
        diff_table.add_column("")
        diff_table.add_column("Planned")
        diff_table.add_column("")

        for label, current, planned, compare_type, field_name in diff_rows:
            if field_name in skipped:
                diff_table.add_row(
                    label,
                    f"[dim]{current}[/dim]" if current.strip() else "[dim]—[/dim]",
                    "",
                    "",
                    "[dim]skipped[/dim]",
                )
                continue

            matches = _compare_setting(current, planned, compare_type)
            if not current.strip():
                arrow = "→"
                status = ""
                current_display = "[dim]unknown[/dim]"
                planned_display = f"[yellow]{planned}[/yellow]"
            elif matches:
                arrow = ""
                status = "[dim]no change[/dim]"
                current_display = f"[dim]{current}[/dim]"
                planned_display = ""
            else:
                arrow = "→"
                status = "[yellow]changed[/yellow]"
                current_display = current
                planned_display = f"[yellow]{planned}[/yellow]"

            diff_table.add_row(
                label, current_display, arrow, planned_display, status,
            )

        console.print(diff_table)
        console.print()

    # Planned commands
    cmds = results.get("planned_commands", "")
    if cmds:
        cmd_table = Table(
            title="Commands to Execute",
            border_style="yellow",
            show_lines=False,
        )
        cmd_table.add_column("#", style="dim", width=4)
        cmd_table.add_column("Command")
        for i, cmd in enumerate(cmds.split("\n"), 1):
            cmd_table.add_row(str(i), cmd)
        console.print(cmd_table)
        console.print()

    # Planned uploads
    uploads = results.get("planned_uploads", "")
    if uploads:
        console.print("[bold]Files to Upload:[/bold]")
        for upload in uploads.split("\n"):
            console.print(f"  [yellow]↑[/yellow] {upload}")
        console.print()

    # Current network info
    ipconfig = results.get("current_ipconfig", "")
    if ipconfig:
        console.print("[bold]Current Network Configuration:[/bold]")
        console.print(ipconfig)
        console.print()

    console.print("[dim]No changes were made to the device.[/dim]")
    console.print()


RESTORE_PHASE_NAMES = [
    "Initialize",
    "Reboot (1 of 2)",
    "Restore",
    "Reboot (2 of 2)",
]


def restore_device(
    device: Device,
    username: str,
    password: str,
    console: Console,
    headless: bool = False,
    tracker: _StepTracker | None = None,
    use_key_auth: bool = False,
) -> bool | tuple[bool, _StepTracker]:
    """Initialize and restore a device to factory defaults.

    When headless=True, returns (success, tracker) without displaying.
    Otherwise returns True/False and shows results on console.
    """
    host = device.ip or device.hostname
    if tracker is None:
        tracker = _StepTracker(host, list(RESTORE_PHASE_NAMES))
        tracker._panel_title = f"Restore & Erase {host}"

    if headless:
        success = _run_restore(host, username, password, console, tracker,
                               headless=True, use_key_auth=use_key_auth)
        return success, tracker

    _clear()
    success = _run_restore(host, username, password, console, tracker,
                           use_key_auth=use_key_auth)
    _show_restore_results(console, tracker, host, success)
    return success


def _run_restore(
    host: str,
    username: str,
    password: str,
    console: Console,
    tracker: _StepTracker,
    headless: bool = False,
    use_key_auth: bool = False,
) -> bool:
    """Execute initialize/restore phases inside a Live display."""

    live_cm: Live | _NullLive = _NullLive() if headless else Live(tracker, console=console, refresh_per_second=10)
    with live_cm as live:

        # ── Phase 1: Initialize ────────────────────────────────────────
        tracker.start(0, "Sending initialize command…")
        live.update(tracker)

        try:
            with _quiet_ssh():
                _send_restart_command(host, username, password, "INITIALIZE -y",
                                      use_key_auth=use_key_auth, timeout=30)
        except Exception as e:
            tracker.fail(0, str(e))
            live.update(tracker)
            time.sleep(2)
            return False

        tracker.ok(0, "Initialize command accepted")
        live.update(tracker)
        # The operator has ordered this device wiped.  Whether that also
        # gives it a new host key is not documented, so its old key is
        # dropped here rather than risk stopping between the two halves of
        # a restore; the key it comes back with is recorded afresh.
        hostkeys.forget(host)

        # ── Phase 2: Reboot (1 of 2) ──────────────────────────────────
        tracker.start(1, "Waiting for processor to go offline…")
        live.update(tracker)

        # Whether INITIALIZE restarts the device by itself differs between
        # models, so going offline is watched for but not demanded here.
        if not _await_restart(host, username, password, tracker, 1, live,
                              use_key_auth=use_key_auth, must_go_down=False,
                              down_timeout=INITIALIZE_SETTLE_TIMEOUT):
            return False

        # ── Phase 3: Restore ──────────────────────────────────────────
        tracker.start(2, "Sending restore command…")
        live.update(tracker)

        try:
            with _quiet_ssh():
                _send_restart_command(host, username, password, "RESTORE -y",
                                      use_key_auth=use_key_auth, timeout=30)
        except Exception as e:
            tracker.fail(2, str(e))
            live.update(tracker)
            time.sleep(2)
            return False

        tracker.ok(2, "Restore command accepted")
        live.update(tracker)

        # ── Phase 4: Reboot (2 of 2) ──────────────────────────────────
        tracker.start(3, "Waiting for processor to go offline…")
        live.update(tracker)

        # The account is gone after a restore, so the device is not logged
        # into; it only has to answer again.
        if not _await_restart(host, username, password, tracker, 3, live,
                              use_key_auth=use_key_auth, login=False):
            return False

        # "Restored" is a claim about the device, so check it: a factory
        # device asks for a new account.  Anything else means the restore
        # did not take, and the old configuration may still be on it.
        tracker.start(3, "Confirming factory state…")
        live.update(tracker)
        with _quiet_ssh():
            factory = CrestronFirstBoot.check_first_boot(host)
        if not factory:
            tracker.fail(3, "Back online but not in first-boot state — the "
                            "restore is not confirmed. Check the device")
            live.update(tracker)
            time.sleep(2)
            return False
        tracker.ok(3, "Back online in first-boot state")
        live.update(tracker)
        hostkeys.forget(host)

        time.sleep(1)

    return all(s in ("ok", "skip") for s in tracker.statuses)


# How long a device may keep answering after being told to restart before
# the restart is declared not to have happened, how long it then has to
# come back, and how often it is asked.
RESTART_DOWN_TIMEOUT = 120
RESTART_UP_TIMEOUT = 300
RESTART_POLL_INTERVAL = 3
INITIALIZE_SETTLE_TIMEOUT = 45


def _clock() -> float:
    return time.monotonic()


def _is_up(host: str) -> bool:
    """True if the device accepts a TCP connection on its SSH port.

    A TCP probe rather than a ping: it works where ICMP is filtered and it
    costs no login.
    """
    return _port_open(host, 22, timeout=2.0)


def _send_restart_command(host: str, username: str, password: str,
                          command: str, use_key_auth: bool = False,
                          timeout: int = 15) -> None:
    """Send a command that restarts the device, and know it was taken.

    The session ending, or no prompt coming back, is the device going
    down.  Failing to connect, or an error reply, raises: the caller must
    not then wait for a restart that is not coming.
    """
    with CrestronSSH(host, username, password, use_key_auth=use_key_auth) as ssh:
        try:
            reply = ssh.send_command(command, timeout=timeout)
        except (PromptTimeout, ConnectionLost, OSError):
            return
        if reply_error(reply):
            raise CommandError(command, reply)


def _await_restart(
    host: str,
    username: str,
    password: str,
    tracker: _StepTracker,
    phase: int,
    live: Live | _NullLive,
    use_key_auth: bool = False,
    must_go_down: bool = True,
    login: bool = True,
    down_timeout: float | None = None,
) -> bool:
    """Wait for a device to go offline and come back.

    A restart is only reported once the device has been seen to stop
    answering and then answer again.  Without the first half, a device
    that ignored the command, or was polled before it had begun shutting
    down, reads as "back online" and the next step runs into a device
    that is halfway through a restart.

    ``must_go_down=False`` watches for the device to go offline but does
    not fail if it never does.  ``login=False`` accepts an open SSH port
    as "back" (used after a factory restore, when the account is gone).
    """
    started = _clock()
    down_limit = RESTART_DOWN_TIMEOUT if down_timeout is None else down_timeout
    went_down = False
    while _clock() - started < down_limit:
        # Two misses in a row, so one dropped packet is not a restart.
        if not _is_up(host):
            time.sleep(1)
            if not _is_up(host):
                went_down = True
                break
        tracker.details[phase] = (
            f"Waiting for it to go offline… {int(_clock() - started)}s")
        live.update(tracker)
        time.sleep(1)

    if not went_down and must_go_down:
        tracker.fail(phase, f"Still answering after {int(down_limit)}s — "
                            "it did not restart")
        live.update(tracker)
        time.sleep(2)
        return False

    offline_at = _clock()
    while _clock() - offline_at < RESTART_UP_TIMEOUT:
        waited = int(_clock() - started)
        if _is_up(host):
            if not login:
                tracker.ok(phase, f"Back online after {waited}s")
                live.update(tracker)
                return True
            tracker.details[phase] = f"Answering — checking login… {waited}s"
            live.update(tracker)
            with _quiet_ssh():
                state = _login_state(host, username, password,
                                     use_key_auth=use_key_auth)
            if state == LOGIN_OK:
                detail = f"Back online after {int(_clock() - started)}s"
                if not went_down:
                    detail += " (did not go offline)"
                tracker.ok(phase, detail)
                live.update(tracker)
                return True
            if state in (LOGIN_REFUSED, LOGIN_KEY_CHANGED):
                # Polling a refused login is how an account gets locked
                # out, and a changed host key will not change back.  Stop
                # at the first one.
                detail = _login_failure(state, username)
                tracker.fail(phase, "Back online, but "
                             + detail[0].lower() + detail[1:])
                live.update(tracker)
                time.sleep(2)
                return False
        else:
            tracker.details[phase] = f"Offline — waiting for it to return… {waited}s"
            live.update(tracker)
        time.sleep(RESTART_POLL_INTERVAL)

    tracker.fail(phase, f"Did not come back at {host} within {RESTART_UP_TIMEOUT}s")
    live.update(tracker)
    time.sleep(2)
    return False


def _show_restore_results(
    console: Console,
    tracker: _StepTracker,
    host: str,
    success: bool,
) -> None:
    """Display restore results summary."""
    _clear()

    if success:
        title = "[bold green]Restore & Erase Complete[/bold green]"
        border = "green"
    else:
        title = "[bold red]Restore & Erase Failed[/bold red]"
        border = "red"

    console.print(
        Panel(
            tracker.render_static(),
            title=title,
            border_style=border,
            padding=(1, 2),
        )
    )
    console.print()

    if success:
        console.print(f"[green][OK][/green] {escape(host)} has been restored to factory defaults.")
        console.print("[dim]Confirmed: the device is asking for a new account.[/dim]")
    else:
        console.print(
            "[yellow][WARN][/yellow] Do not assume the device was erased. A restored "
            "device returns to DHCP and may have a new address — run discovery "
            "to find it, then check that it asks for a new account."
        )
    console.print()


FIRMWARE_NOT_REQUESTED = "Not requested — firmware left alone"

# How long a device gets to answer on a new static address.
ADDRESS_CHANGE_TIMEOUT = 90


def network_commands(net: NetworkConfig) -> list[tuple[str, str]]:
    """The commands that apply ``net``, in order, each with a short label.

    Used by the dry run and by the real run, so the two cannot drift.  The
    DHCP switch comes last and carries ``/now``: every address setting is
    in place before the one command that activates them.
    """
    commands: list[tuple[str, str]] = []
    if net.hostname:
        commands.append((f"HOSTNAME {net.hostname}", f"Hostname → {net.hostname}"))
    if net.mode == "dhcp":
        commands.append(("DHCP 0 ON /now", "Enabling DHCP"))
        return commands
    commands += [
        (f"IPADDRESS 0 {net.ip_address}", f"IP → {net.ip_address}"),
        (f"IPMASK 0 {net.subnet_mask}", f"Mask → {net.subnet_mask}"),
        (f"DEFROUTER 0 {net.gateway}", f"Gateway → {net.gateway}"),
    ]
    commands += [(f"ADDDNS {dns}", f"DNS → {dns}") for dns in net.dns_servers]
    commands.append(("DHCP 0 OFF /now", "Disabling DHCP"))
    return commands


def _resolves_to(host: str) -> str:
    """The IPv4 address ``host`` names, or '' if that cannot be told."""
    try:
        return socket.gethostbyname(host)
    except (OSError, UnicodeError):
        return ""


def _address_in_use(address: str, current_host: str) -> bool:
    """True if ``address`` answers a ping and is not the device itself."""
    if address in (current_host, _resolves_to(current_host)):
        return False
    return _ping(address)


def _apply_network(host: str, username: str, password: str, net: NetworkConfig,
                   config: Config, tracker: _StepTracker, live: Live | _NullLive,
                   results: dict[str, str]) -> str:
    """Phase 4: apply ``net`` and confirm the device is where it should be.

    Returns the address to use from here on ('' if it has not changed).
    Raises on anything that leaves the outcome in doubt; the caller fails
    the phase with the message.
    """
    static = net.mode == "static"
    if static and _address_in_use(net.ip_address, host):
        raise CrestronError(
            f"{net.ip_address} already answers on the network — not assigned, "
            "nothing was changed")

    commands = network_commands(net)
    activate, _label = commands[-1]
    with CrestronSSH(host, username, password,
                     use_key_auth=config.ssh_key_auth) as ssh:
        for i, (cmd, desc) in enumerate(commands[:-1]):
            tracker.details[3] = f"{desc} ({i + 1}/{len(commands)})"
            live.update(tracker)
            # A rejected setting must stop the run here, before the
            # addressing mode is switched underneath it.
            _send_checked(ssh, cmd)

        tracker.details[3] = f"{_label} ({len(commands)}/{len(commands)})"
        live.update(tracker)
        # The address change normally cuts this session.
        if _send_expecting_drop(ssh, activate):
            tracker.details[3] = "Verifying…"
            live.update(tracker)
            results["ip_config"] = ssh.send_command("IPCONFIG /ALL", timeout=20)

    if not static:
        detail = "DHCP enabled"
        if net.hostname:
            detail += f" — hostname: {net.hostname}"
        if "ip_config" not in results:
            detail += " (session ended; the lease may have moved the device)"
        tracker.ok(3, detail)
        return ""

    # A static address is only "set" once the device answers on it.
    tracker.details[3] = f"Waiting for {net.ip_address} to answer…"
    live.update(tracker)
    state = _await_login(net.ip_address, username, password,
                         use_key_auth=config.ssh_key_auth,
                         timeout=ADDRESS_CHANGE_TIMEOUT)
    if state == LOGIN_REFUSED:
        raise CrestronError(
            f"Something answers at {net.ip_address} but refused the login — "
            "is the address already taken by another device?")
    if state == LOGIN_KEY_CHANGED:
        raise CrestronError(
            f"Settings were sent, but {net.ip_address} answers with the SSH "
            "host key of a different device seen there before, so it was not "
            "logged into. If that device is gone, forget its key (Settings → "
            f"SSH Host Keys) and check {net.ip_address} by hand")
    if state != LOGIN_OK:
        raise CrestronError(
            f"Settings were sent, but nothing answered at {net.ip_address} "
            f"within {ADDRESS_CHANGE_TIMEOUT}s. If that address is not "
            f"reachable from this computer, finish from one that can reach it; "
            f"the device was last seen at {host}")
    tracker.ok(3, f"{net.ip_address}/{net.subnet_mask} — answering")
    return net.ip_address


def _await_login(host: str, username: str, password: str,
                 use_key_auth: bool = False, timeout: float = 60,
                 interval: float = 3) -> str:
    """Poll until ``host`` accepts the login, refuses it, or time runs out.

    Stops at the first refusal: only "no answer" is worth asking again.
    """
    deadline = time.monotonic() + timeout
    while True:
        with _quiet_ssh():
            state = _login_state(host, username, password, use_key_auth=use_key_auth)
        if state != LOGIN_UNREACHABLE or time.monotonic() >= deadline:
            return state
        time.sleep(interval)


def install_firmware(host: str, username: str, password: str, package: Path,
                     use_key_auth: bool = False) -> tuple[bool, str]:
    """Send a firmware package to a device and start the install.

    Returns (started, detail).  The upload must succeed; after it the device
    is told to install and normally drops the session as it restarts, which
    is not an error.  An explicit error reply is reported.
    """
    if not sftp_upload(host, username, password, str(package), "/firmware",
                       use_key_auth=use_key_auth):
        return False, "Upload failed — firmware not installed"
    try:
        with CrestronSSH(host, username, password, use_key_auth=use_key_auth) as ssh:
            reply = ssh.send_command("PUF", timeout=60)
    except (PromptTimeout, ConnectionLost):
        return True, "installing (device will restart)"
    except Exception as exc:
        return True, f"uploaded, but could not confirm the install started: {exc}"
    error = reply_error(reply)
    if error:
        return False, f"Uploaded, but the device refused to install it: {error}"
    return True, "installing (device will restart)"


def _login_state(host: str, username: str, password: str,
                 use_key_auth: bool = False) -> str:
    """One login attempt: LOGIN_OK, LOGIN_REFUSED, LOGIN_KEY_CHANGED or
    LOGIN_UNREACHABLE."""
    return probe_login(host, username, password, timeout=5,
                       use_key_auth=use_key_auth)


def _try_login(host: str, username: str, password: str,
               use_key_auth: bool = False) -> bool:
    """Quick SSH login test."""
    return _login_state(host, username, password,
                        use_key_auth=use_key_auth) == LOGIN_OK


def _login_failure(state: str, username: str) -> str:
    """Tracker text for a login that did not succeed."""
    if state == LOGIN_REFUSED:
        return (f"Login refused for '{username}' — check the username and "
                "password. Not retried, so the account is not locked out")
    if state == LOGIN_KEY_CHANGED:
        return HOST_KEY_CHANGED_TEXT[0].upper() + HOST_KEY_CHANGED_TEXT[1:]
    return "No SSH answer — check the address, cabling and that SSH is enabled"


def first_boot_web_ports(config: Config) -> tuple[int, ...]:
    """Secure web ports this configuration moves devices to, other than 443.

    A device this tool has provisioned serves its web UI there, so the
    first-boot check must look there before it falls back to an SSH login.
    """
    ports: list[int] = []
    candidates = [config.secure_web_port]
    candidates += [p.secure_web_port for p in config.profiles.values()]
    for value in candidates:
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if 0 < value < 65536 and value != 443 and value not in ports:
            ports.append(value)
    return tuple(ports)


def _is_first_boot(host: str, device: Device, config: Config) -> bool:
    """Positively detect first boot, at most once per device."""
    if device.first_boot_checked:
        return device.is_first_boot
    with _quiet_ssh():
        found = CrestronFirstBoot.check_first_boot(
            host, budget=config.discovery_probe_timeout,
            web_ports=first_boot_web_ports(config))
    device.first_boot_checked = True
    return bool(found)


@dataclass
class _AccountResult:
    ok: bool
    detail: str


def _establish_account(host: str, device: Device, username: str,
                       password: str, config: Config) -> _AccountResult:
    """Phase 1: end with a working login for ``username``, or say why not.

    The rules that keep this from locking anyone out:

    * A login the device refuses is tried once.  It is never repeated.
    * The first-boot account is created only on a device that has been
      positively identified as first boot — never as a guess because a
      login failed.  On a provisioned device that guess is a failed login
      as ``crestron``, on top of the one that just failed.
    * An account is never created with an empty password.
    """
    if not device.is_first_boot:
        with _quiet_ssh():
            state = _login_state(host, username, password,
                                 use_key_auth=config.ssh_key_auth)
        if state == LOGIN_OK:
            return _AccountResult(True, f"Logged in as '{username}'")
        if state == LOGIN_UNREACHABLE:
            return _AccountResult(False, _login_failure(state, username))
        if state == LOGIN_KEY_CHANGED and \
                hostkeys.mode() != HOST_KEYS_FIRST_BOOT:
            # Not even asked whether it is first boot: a device that shows
            # a new key and then asks for a new administrator password is
            # exactly what an impostor would do.
            return _AccountResult(False, _login_failure(state, username))
        if not _is_first_boot(host, device, config):
            return _AccountResult(False, _login_failure(state, username))
        device.is_first_boot = True

    if not password:
        return _AccountResult(
            False, "First boot — a password is required to create the account")

    try:
        with _quiet_ssh():
            created = CrestronFirstBoot.try_create_account(host, username, password)
    except HostKeyChanged:
        return _AccountResult(False, _login_failure(LOGIN_KEY_CHANGED, username))
    if created:
        return _AccountResult(True, f"Account '{username}' created")

    # The account may have been created moments ago (a re-run, or a second
    # operator).  One login settles it.
    with _quiet_ssh():
        state = _login_state(host, username, password,
                             use_key_auth=config.ssh_key_auth)
    if state == LOGIN_OK:
        return _AccountResult(True, f"Account '{username}' already exists")
    if state == LOGIN_REFUSED:
        return _AccountResult(
            False, f"Could not create '{username}' and the login was refused — "
                   "not retried, so the account is not locked out")
    if state == LOGIN_KEY_CHANGED:
        return _AccountResult(False, _login_failure(state, username))
    return _AccountResult(
        False, "Could not create the account — the device stopped answering")


def _ping(host: str) -> bool:
    """Ping a host once. Cross-platform."""
    # A name that begins with "-" would be read by ping as an option.
    if not host or host.startswith("-"):
        return False
    param = "-n" if platform.system() == "Windows" else "-c"
    timeout_param = "-w" if platform.system() == "Windows" else "-W"
    try:
        result = subprocess.run(
            ["ping", param, "1", timeout_param, "2", host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


# --------------------------------------------------------------------------- #
#  Program Upload
# --------------------------------------------------------------------------- #

PROGRAM_PHASE_NAMES = [
    "Upload Program",
    "Load Program",
]


def upload_program(
    host: str,
    username: str,
    password: str,
    program_path: str,
    slot: int,
    console: Console,
    headless: bool = False,
    tracker: _StepTracker | None = None,
    use_key_auth: bool = False,
) -> bool | tuple[bool, _StepTracker]:
    """Upload a program file to a processor and load it.

    1. SFTP the file to /programXX/
    2. Run PROGLOAD -P:XX to load it

    When headless=True, returns (success, tracker) without displaying.
    Otherwise returns True/False.
    """
    if tracker is None:
        tracker = _StepTracker(host, list(PROGRAM_PHASE_NAMES))
        tracker._panel_title = f"Program Upload — {host}"

    slot_str = f"{slot:02d}"
    remote_dir = f"/program{slot_str}"
    local = Path(program_path).expanduser()

    live_cm: Live | _NullLive = _NullLive() if headless else Live(tracker, console=console, refresh_per_second=10)
    success = False
    with live_cm as live:
        # ── Phase 1: Upload ────────────────────────────────────────────
        tracker.start(0, f"Uploading {local.name}…")
        live.update(tracker)

        if not local.exists():
            tracker.fail(0, f"File not found: {local}")
            live.update(tracker)
        elif not sftp_upload(host, username, password, str(local), remote_dir, use_key_auth=use_key_auth):
            tracker.fail(0, "Upload failed")
            live.update(tracker)
        else:
            tracker.ok(0, f"{local.name} → {remote_dir}/")
            live.update(tracker)

            # ── Phase 2: Load ──────────────────────────────────────────
            tracker.start(1, f"Loading program in slot {slot_str}…")
            live.update(tracker)

            try:
                with CrestronSSH(host, username, password, use_key_auth=use_key_auth) as ssh:
                    ssh.send_command(f"PROGLOAD -P:{slot_str}", timeout=120,
                                     check=True)
                    tracker.ok(1, f"Slot {slot_str} loaded")
                    success = True
            except Exception as e:
                tracker.fail(1, str(e))
            live.update(tracker)

    if headless:
        return success, tracker

    if success:
        console.print()
        console.print(f"[green][OK][/green] Program uploaded and loaded in slot {slot_str}")
    return success


# --------------------------------------------------------------------------- #
#  Parallel Execution
# --------------------------------------------------------------------------- #

@dataclass
class DeviceResult:
    """Outcome of a parallel action on a single device."""
    device_label: str
    action: str
    success: bool
    tracker: _StepTracker
    results: dict[str, str] = field(default_factory=dict)


class _ParallelDisplay:
    """Combined live renderable showing per-step progress of all parallel actions."""

    def __init__(self, device_results: list[DeviceResult]) -> None:
        self._results = device_results
        self._spinner = Spinner("dots", style="cyan")

    def _step_icons(self, tracker: _StepTracker) -> Text:
        """Build a compact step progress line like: ✓ ✓ ● ○ ○ ○"""
        parts: list[tuple[str, str]] = []
        for i, s in enumerate(tracker.statuses):
            if s == "ok":
                parts.append(("✓", "green"))
            elif s == "fail":
                parts.append(("✗", "red"))
            elif s == "skip":
                parts.append(("–", "dim"))
            elif s == "active":
                parts.append(("●", "cyan bold"))
            else:
                parts.append(("○", "dim"))
        result = Text()
        for j, (char, style) in enumerate(parts):
            if j > 0:
                result.append(" ")
            result.append(char, style=style)
        return result

    def __rich__(self) -> Panel:
        outer = Table.grid(padding=(0, 0))
        outer.add_column()

        for dr in self._results:
            tracker = dr.tracker

            # Find active/last phase info
            active_detail = ""
            overall = "pending"
            for i, s in enumerate(tracker.statuses):
                if s == "active":
                    overall = "active"
                    active_detail = tracker.phases[i]
                    d = tracker.details[i]
                    if d:
                        active_detail += f" — {escape(d)}"
                    break
                elif s == "fail":
                    overall = "fail"
                    active_detail = tracker.phases[i]
                    d = tracker.details[i]
                    if d:
                        active_detail += f" — {escape(d)}"
                    break
            if overall == "pending" and all(
                s in ("ok", "skip") for s in tracker.statuses
            ):
                overall = "done"

            # Device header row with status icon
            row = Table.grid(padding=(0, 1))
            row.add_column(width=3)
            row.add_column(min_width=30)
            row.add_column()

            if overall == "active":
                icon: object = self._spinner
                label = Text.from_markup(
                    f"[bold cyan]{dr.device_label}[/bold cyan]"
                )
            elif overall == "fail":
                icon = Text.from_markup("[red]✗[/red]")
                label = Text.from_markup(
                    f"[red]{dr.device_label}[/red]"
                )
            elif overall == "done":
                icon = Text.from_markup("[green]✓[/green]")
                label = Text.from_markup(f"{dr.device_label}")
            else:
                icon = Text.from_markup("[dim]○[/dim]")
                label = Text.from_markup(f"[dim]{dr.device_label}[/dim]")

            steps = self._step_icons(tracker)
            row.add_row(icon, label, steps)
            outer.add_row(row)

            # Detail line showing current/last phase
            if active_detail:
                detail_style = "red" if overall == "fail" else "dim"
                outer.add_row(
                    Text.from_markup(f"    [{detail_style}]{active_detail}[/{detail_style}]")
                )
            elif overall == "done":
                outer.add_row(Text.from_markup("    [dim]Complete[/dim]"))
            else:
                outer.add_row(Text.from_markup("    [dim]Waiting…[/dim]"))

            # Spacer between devices
            outer.add_row(Text(""))

        return Panel(
            outer,
            title="[bold]Parallel Execution[/bold]",
            border_style="cyan",
            padding=(1, 2),
        )


# --------------------------------------------------------------------------- #
#  Bulk common-settings push
# --------------------------------------------------------------------------- #

# An IPv4 address in dot-decimal notation.
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# A line that carries a field label, e.g. "DNS Server....... 10.0.0.1".
# Used to tell a labelled line from a bare continuation line.
_LABELLED_LINE_RE = re.compile(r"[A-Za-z]{2,}")


def parse_dns_servers(ipconfig_output: str) -> list[str]:
    """Extract the configured DNS servers from ``IPCONFIG /ALL`` output.

    Written to tolerate several layouts, because the exact wording varies
    between Crestron models and firmware revisions.  Any line whose label
    mentions DNS contributes every IPv4 address on it, and bare
    address-only lines immediately following one are treated as
    continuations (the multi-server layout).

    Returns addresses in the order seen, de-duplicated, with unset
    placeholders (0.0.0.0) dropped.  An unrecognised layout yields an empty
    list rather than a wrong answer.
    """
    found: list[str] = []
    in_dns_block = False

    for raw in ipconfig_output.splitlines():
        line = raw.strip()
        if not line:
            in_dns_block = False
            continue

        addresses = _IPV4_RE.findall(line)
        is_dns_label = "dns" in line.lower()

        if is_dns_label:
            # A DNS label with no address (e.g. "DNS Suffix ... :") still
            # opens the block, so a following bare address is picked up.
            found.extend(addresses)
            in_dns_block = True
            continue

        # A different labelled field ends the DNS block.
        label_part = _IPV4_RE.sub("", line)
        if _LABELLED_LINE_RE.search(label_part):
            in_dns_block = False
            continue

        if in_dns_block:
            found.extend(addresses)

    seen: set[str] = set()
    servers: list[str] = []
    for addr in found:
        if addr in ("0.0.0.0", "255.255.255.255") or addr in seen:
            continue
        # Reject malformed matches like 999.1.1.1
        if any(int(octet) > 255 for octet in addr.split(".")):
            continue
        seen.add(addr)
        servers.append(addr)
    return servers


def plan_dns_changes(
    desired: list[str],
    current: list[str],
    mode: str = "replace",
) -> tuple[list[str], list[str]]:
    """Work out which DNS servers to remove and which to add.

    In "replace" mode the device's list is reconciled against ``desired``;
    in "append" mode nothing is removed.  Servers already present are left
    alone, so applying the same list twice is a no-op.

    Returns ``(to_remove, to_add)``.
    """
    desired_unique = list(dict.fromkeys(d for d in desired if d))
    to_add = [d for d in desired_unique if d not in current]
    if mode == "append":
        return [], to_add
    to_remove = [c for c in current if c not in desired_unique]
    return to_remove, to_add


def build_common_setting_commands(
    settings: CommonSettings,
    current_dns: list[str] | None = None,
    now: datetime | None = None,
) -> list[tuple[str, str]]:
    """Build the CLI commands for a bulk settings push.

    Returns ``(command, human_label)`` pairs in the order they should be
    sent.  ``current_dns`` is what the device reports today, used to compute
    a minimal set of DNS changes; pass None to skip reconciliation and only
    add.  Only fields set on ``settings`` produce commands, so an empty
    bundle produces an empty list.
    """
    cmds: list[tuple[str, str]] = []

    if settings.timezone is not None:
        cmds.append((f"TIMEZONE {settings.timezone}",
                     f"Timezone → {settings.timezone}"))

    if settings.sync_time:
        stamp = now or datetime.now()
        cmds.append((
            f"TIMEDATE {stamp.strftime('%H:%M:%S')} {stamp.strftime('%m-%d-%Y')}",
            "Set date/time",
        ))

    if settings.ntp_server is not None:
        cmds.append((f"SNTP SERVER:{settings.ntp_server}",
                     f"NTP → {settings.ntp_server}"))

    # One SYNC covers both a new server and an explicit time sync.
    if settings.ntp_server is not None or settings.sync_time:
        cmds.append(("SNTP SYNC", "Sync time"))

    if settings.dns_servers is not None:
        to_remove, to_add = plan_dns_changes(
            settings.dns_servers, current_dns or [], settings.dns_mode,
        )
        for dns in to_remove:
            cmds.append((f"REMDNS {dns}", f"Remove DNS {dns}"))
        for dns in to_add:
            cmds.append((f"ADDDNS {dns}", f"Add DNS {dns}"))

    if settings.web_port is not None:
        cmds.append((f"WEBPORT {settings.web_port}",
                     f"Web port → {settings.web_port}"))
    if settings.secure_web_port is not None:
        cmds.append((f"SECUREWEBPORT {settings.secure_web_port}",
                     f"Secure web port → {settings.secure_web_port}"))
    if settings.user_login_attempts is not None:
        cmds.append((f"SETUSERLOGINATTEMPTS {settings.user_login_attempts}",
                     f"User login attempts → {settings.user_login_attempts}"))
    if settings.user_lockout_time is not None:
        cmds.append((f"SETUSERLOCKOUTTIME {settings.user_lockout_time}",
                     f"User lockout time → {settings.user_lockout_time}"))
    if settings.login_attempts is not None:
        cmds.append((f"SETLOGINATTEMPTS {settings.login_attempts}",
                     f"Console login attempts → {settings.login_attempts}"))
    if settings.lockout_time is not None:
        cmds.append((f"SETLOCKOUTTIME {settings.lockout_time}",
                     f"Console lockout time → {settings.lockout_time}"))
    if settings.fips_mode is not None:
        cmds.append((f"FIPSMODE {settings.fips_mode}",
                     f"FIPS mode → {settings.fips_mode}"))

    return cmds


@dataclass
class SettingsPushResult:
    """Outcome of pushing common settings to one device."""

    host: str
    success: bool
    detail: str = ""
    commands: list[str] = field(default_factory=list)
    current_dns: list[str] = field(default_factory=list)


def apply_common_settings(
    device: Device,
    username: str,
    password: str,
    settings: CommonSettings,
    config: Config,
    dry_run: bool = False,
) -> SettingsPushResult:
    """Push the settings in ``settings`` to one device.

    Opens a single SSH session, reads the current DNS list when DNS is being
    reconciled, then sends only the commands the bundle calls for.  Never
    touches IP address, mask, gateway or hostname, and never reboots.

    Safe to call concurrently for different devices.
    """
    host = device.ip or device.hostname
    if settings.is_empty:
        return SettingsPushResult(host, True, "Nothing to apply")

    needs_current_dns = (
        settings.dns_servers is not None and settings.dns_mode == "replace"
    )

    try:
        with CrestronSSH(host, username, password,
                         use_key_auth=config.ssh_key_auth) as ssh:
            if not device.model and ssh.model:
                device.model = ssh.model

            current_dns: list[str] = []
            if needs_current_dns:
                ipconfig = ssh.send_command("IPCONFIG /ALL", timeout=15)
                current_dns = parse_dns_servers(ipconfig)

            cmds = build_common_setting_commands(settings, current_dns)
            if not cmds:
                return SettingsPushResult(
                    host, True, "Already up to date", [], current_dns,
                )

            if dry_run:
                return SettingsPushResult(
                    host, True, f"Would send {len(cmds)} command(s)",
                    [c for c, _ in cmds], current_dns,
                )

            rejected: list[str] = []
            warnings: list[str] = []
            for cmd, _label in cmds:
                reply = ssh.send_command(cmd, timeout=_command_timeout(cmd))
                error = reply_error(reply)
                if error:
                    note = f"{cmd.split(None, 1)[0]}: {error}"
                    (warnings if _is_best_effort(cmd) else rejected).append(note)

            sent = [c for c, _ in cmds]
            if rejected:
                return SettingsPushResult(
                    host, False,
                    f"{len(rejected)} of {len(cmds)} rejected — {rejected[0]}"[:110],
                    sent, current_dns,
                )

            detail = f"{len(cmds) - len(warnings)} command(s) applied"
            if warnings:
                detail += f", warning — {warnings[0]}"
            if settings.needs_reboot:
                detail += " (reboot needed for FIPS)"
            return SettingsPushResult(host, True, detail[:110], sent, current_dns)
    except Exception as e:
        return SettingsPushResult(host, False, str(e)[:110])
