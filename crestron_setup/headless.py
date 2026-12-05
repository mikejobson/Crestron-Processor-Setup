"""Commands that run without prompts.

``crestron-setup plan --batch FILE`` is the dry run of a batch file for a
script or a CI job: it validates the config and the batch file, logs into
each device once to read its current state, and writes what provisioning
*would* send as JSON.  It changes nothing on any device.

Nothing here asks a question, draws a screen or checks for an update, and
a password is never taken from the command line.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from . import __version__, hostkeys
from .batch import BatchEntry, BatchFileError, load_batch
from .cli import _parallel_workers
from .config import ConfigError, _write_private, load_config
from .models import Config, Device, UnknownProfileError, resolve_profile, setting_warnings
from .provisioning import first_boot_web_ports, provision_device
from .ssh import CrestronFirstBoot, redact_command

EXIT_OK = 0             # every device was read and has a plan
EXIT_DEVICE_FAILED = 1  # at least one device could not be planned
EXIT_USAGE = 2          # nothing was contacted: bad arguments, config or batch file

PASSWORD_ENV = "CRESTRON_SETUP_PASSWORD"


class PlanError(Exception):
    """The plan cannot be started.  No device has been contacted."""

    def __init__(self, problems: list[str] | str):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


@dataclass
class DevicePlan:
    """What the dry run found for one row of the batch file."""

    row: int
    host: str
    profile: str
    ok: bool = False
    first_boot: bool = False
    model: str = ""
    firmware_version: str = ""
    steps: list[dict[str, str]] = field(default_factory=list)
    planned_commands: list[str] = field(default_factory=list)
    planned_uploads: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict:
        data = {
            "row": self.row, "host": self.host, "profile": self.profile,
            "ok": self.ok, "first_boot": self.first_boot, "model": self.model,
            "firmware_version": self.firmware_version, "steps": self.steps,
            "planned_commands": self.planned_commands,
            "planned_uploads": self.planned_uploads, "warnings": self.warnings,
        }
        if self.error:
            data["error"] = self.error
        return data


def add_plan_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "plan",
        help="Dry-run a batch file without prompts and write the plan as JSON",
        description=(
            "Validate the config and a batch file, read each device's current "
            "state over one login, and write what provisioning would send as "
            "JSON. Nothing is changed on any device."),
        epilog=(
            "Exit status: 0 every device has a plan; 1 at least one device "
            "could not be read; 2 nothing was contacted (bad arguments, config "
            f"or batch file). The shared password is read from ${PASSWORD_ENV} "
            "or --password-file, never from the command line."),
    )
    parser.add_argument("--batch", required=True, metavar="FILE",
                        help="CSV or YAML device list (see examples/)")
    parser.add_argument("--out", metavar="FILE",
                        help="write the JSON here (owner-readable only) instead "
                             "of standard output")
    parser.add_argument("--username", metavar="NAME",
                        help="account for rows that carry no credentials "
                             "(default: default_username from the config)")
    parser.add_argument("--password-env", metavar="VAR", default=PASSWORD_ENV,
                        help="environment variable holding the shared password "
                             f"(default: {PASSWORD_ENV})")
    parser.add_argument("--password-file", metavar="FILE",
                        help="file holding the shared password on its first "
                             "line; it must not be readable by other users")
    parser.add_argument("--profile", metavar="NAME",
                        help="profile for rows that name none")
    parser.add_argument("--firmware", action="store_true",
                        help="include the firmware check in the plan")
    return parser


def password_file_problem(path: Path) -> str | None:
    """Why ``path`` must not be used as a password file, or None."""
    try:
        info = path.stat()
    except OSError as exc:
        return f"password file {path}: {exc.strerror or exc}"
    if not stat.S_ISREG(info.st_mode):
        return f"password file {path} is not a file"
    if os.name == "posix" and info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        return (f"password file {path} can be read by other users — "
                f"run: chmod 600 {path}")
    return None


def read_shared_password(password_file: str | None, password_env: str,
                         environ: dict | None = None) -> str:
    """The shared password from the file or the environment; "" if neither."""
    environ = os.environ if environ is None else environ
    if password_file:
        path = Path(password_file).expanduser()
        problem = password_file_problem(path)
        if problem:
            raise PlanError(problem)
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        password = lines[0].rstrip("\r\n") if lines else ""
        if not password:
            raise PlanError(f"password file {path} is empty")
        return password
    return environ.get(password_env, "")


def _credentials(entries: list[BatchEntry], config: Config, username: str | None,
                 shared_password: str) -> list[tuple[str, str]]:
    """Credentials per row.  A row is never half-filled from the shared ones."""
    shared_user = username or config.default_username
    if any(not entry.has_credentials for entry in entries):
        rows = ", ".join(str(e.row) for e in entries if not e.has_credentials)
        if not shared_user:
            raise PlanError(
                f"Row(s) {rows} have no credentials and no --username was given "
                "(nor default_username in the config)")
        if not shared_password and not config.ssh_key_auth:
            raise PlanError(
                f"Row(s) {rows} have no credentials, ssh_key_auth is off, and no "
                "shared password was given (--password-file or the environment)")
    return [
        (entry.username, entry.password) if entry.has_credentials
        else (shared_user, shared_password)
        for entry in entries
    ]


def _plan_one(entry: BatchEntry, device: Device, creds: tuple[str, str],
              profile: str | None, config: Config, skip_firmware: bool | None) -> DevicePlan:
    plan = DevicePlan(row=entry.row, host=entry.host, profile=profile or "default",
                      first_boot=bool(device.is_first_boot))
    try:
        success, tracker, results = provision_device(  # type: ignore[misc]
            device, creds[0], creds[1], config, None,  # type: ignore[arg-type]
            skip_firmware=skip_firmware, headless=True, dry_run=True,
            profile_name=profile)
    except Exception as exc:  # one device must not lose the others' plans
        plan.error = _scrub(f"{type(exc).__name__}: {exc}", creds[1])
        return plan

    plan.ok = bool(success)
    plan.first_boot = bool(device.is_first_boot) or "first_boot_skip" in results
    plan.model = results.get("model", "") or device.model
    plan.firmware_version = results.get("puf_version", "")
    plan.steps = [
        {"name": name, "status": status, "detail": _scrub(detail, creds[1])}
        for name, status, detail in zip(tracker.phases, tracker.statuses, tracker.details)
    ]
    plan.planned_commands = [
        redact_command(c) for c in results.get("planned_commands", "").splitlines() if c]
    plan.planned_uploads = [
        u for u in results.get("planned_uploads", "").splitlines() if u]
    for key in ("warnings", "network_warning"):
        plan.warnings += [w for w in results.get(key, "").splitlines() if w]
    if not plan.ok:
        failed = next((s for s in plan.steps if s["status"] == "fail"), None)
        plan.error = (f"{failed['name']}: {failed['detail']}" if failed
                      else "the dry run did not finish")
    return plan


def _scrub(text: str, password: str) -> str:
    return text.replace(password, "****") if password else text


def build_plan(config: Config, batch_path: Path, username: str | None = None,
               shared_password: str = "", profile: str | None = None,
               firmware: bool = False) -> dict:
    """Dry-run every row of ``batch_path`` and return the report.

    Raises PlanError — before any device is contacted — for a batch file,
    profile or set of credentials that cannot be used.
    """
    try:
        entries = load_batch(batch_path, known_profiles=config.profiles)
    except BatchFileError as exc:
        raise PlanError([f"{batch_path.name}: {p}" for p in exc.problems]) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanError(f"{batch_path}: {exc}") from exc

    try:
        resolve_profile(profile, config)
    except UnknownProfileError as exc:
        raise PlanError(str(exc)) from exc

    creds = _credentials(entries, config, username, shared_password)
    profiles = [entry.profile or profile for entry in entries]
    devices = [Device(ip=entry.host) for entry in entries]

    # Know which devices are factory-fresh before anyone logs in, as the
    # interactive batch flow does.
    states = CrestronFirstBoot.check_first_boot_batch(
        [entry.host for entry in entries],
        budget=config.discovery_probe_timeout,
        max_workers=config.discovery_probe_workers,
        web_ports=first_boot_web_ports(config),
    )
    for device, entry in zip(devices, entries):
        device.is_first_boot = bool(states.get(entry.host))
        device.first_boot_checked = True

    skip_firmware = False if firmware else None
    with ThreadPoolExecutor(max_workers=_parallel_workers(len(entries))) as pool:
        plans = list(pool.map(
            lambda job: _plan_one(*job, config, skip_firmware),
            zip(entries, devices, creds, profiles)))

    return {
        "tool_version": __version__,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "batch": str(batch_path),
        "dry_run": True,
        "ok": all(plan.ok for plan in plans),
        "config_warnings": setting_warnings(config),
        "devices": [plan.as_dict() for plan in plans],
    }


def run_plan(args: argparse.Namespace, stdout: TextIO | None = None,
             stderr: TextIO | None = None) -> int:
    """``crestron-setup plan``.  Returns the process exit status."""
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr

    def refuse(problems: list[str]) -> int:
        for problem in problems:
            print(f"error: {problem}", file=stderr)
        print("Nothing was contacted.", file=stderr)
        return EXIT_USAGE

    try:
        config = load_config()
    except ConfigError as exc:
        return refuse([f"{exc.path}: {p}" for p in exc.problems])
    hostkeys.configure(config.host_key_checking)

    batch_path = Path(args.batch).expanduser()
    if not batch_path.is_file():
        return refuse([f"batch file not found: {batch_path}"])

    try:
        password = read_shared_password(args.password_file, args.password_env)
        report = build_plan(config, batch_path, username=args.username,
                            shared_password=password, profile=args.profile,
                            firmware=args.firmware)
    except PlanError as exc:
        return refuse(exc.problems)

    text = json.dumps(report, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out).expanduser()
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            _write_private(out_path, text)
        except OSError as exc:
            print(f"error: cannot write {out_path}: {exc.strerror or exc}", file=stderr)
            return EXIT_USAGE
    else:
        stdout.write(text)

    for device in report["devices"]:
        if device["ok"]:
            note = ("first boot — account not created by a dry run"
                    if device["first_boot"]
                    else f"{len(device['planned_commands'])} commands planned")
            print(f"ok    {device['host']}  {note}", file=stderr)
        else:
            print(f"FAIL  {device['host']}  {device.get('error', '')}", file=stderr)
    failed = sum(1 for d in report["devices"] if not d["ok"])
    print(f"{len(report['devices']) - failed} of {len(report['devices'])} device(s) "
          "planned. No device was changed.", file=stderr)
    return EXIT_OK if report["ok"] else EXIT_DEVICE_FAILED
