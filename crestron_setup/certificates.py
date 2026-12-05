"""Installing a CA-signed certificate on a processor.

One implementation for the single-device and the bulk flow.  The order
matters: the web server is only switched to the new certificate after the
device has confirmed it took it.  Switching first, or switching regardless,
leaves the processor's web interface (and anything that talks HTTPS or WSS
to it) serving nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .ssh import (
    ConnectionLost,
    CrestronSSH,
    PromptTimeout,
    redact_command,
    reply_error,
    sftp_remove,
    sftp_upload,
)

# A file name becomes one word of a console command.
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_KEY_BUNDLES = (".pfx", ".p12")
_CERT_SUFFIXES = (".pem", ".cer", ".crt", ".pfx", ".p12")

# Certificate commands do not all answer "ERROR:" when they fail.  Any of
# these in a reply means the step is not known to have worked, and the web
# server is then left on the certificate it already has.
_FAILURE_WORDS = (
    "fail", "invalid", "unable", "could not", "cannot", "can't",
    "not found", "incorrect", "denied", "not supported", "no such",
)


@dataclass
class CertificatePlan:
    """The files to install, and the key password if the bundle has one."""

    cert_file: Path
    key_password: str = ""
    intermediate: Path | None = None
    root: Path | None = None

    @property
    def needs_password(self) -> bool:
        return self.cert_file.suffix.lower() in _KEY_BUNDLES

    def uploads(self) -> list[Path]:
        return [p for p in (self.root, self.intermediate, self.cert_file) if p]

    def steps(self) -> list[tuple[str, str]]:
        """(command, what it does) in the order they are sent."""
        steps: list[tuple[str, str]] = []
        if self.root:
            steps.append((f"CERTIFICATE ADDF {self.root.name} ROOT",
                          "Root CA → ROOT store"))
        if self.intermediate:
            steps.append((f"CERTIFICATE ADDF {self.intermediate.name} INTERMEDIATE",
                          "Intermediate → INTERMEDIATE store"))
        add = f"CERTIFICATE ADDF {self.cert_file.name} WEBSERVER"
        activate = "SSL CA"
        if self.needs_password and self.key_password:
            add += f" {self.key_password}"
            activate += f" -P:{self.key_password}"
        steps.append((add, "Certificate → WEBSERVER store"))
        steps.append((activate, "Activate CA-signed SSL"))
        return steps


@dataclass
class CertificateResult:
    success: bool
    detail: str
    # True once "SSL CA" has been sent; before that the device's TLS
    # configuration is untouched whatever else went wrong.
    ssl_changed: bool = False
    notes: list[str] = field(default_factory=list)


def optional_path(text: str | None) -> Path | None:
    """A path the operator typed, or None for a blank answer."""
    text = (text or "").strip()
    return Path(text).expanduser() if text else None


def plan_problems(plan: CertificatePlan) -> list[str]:
    """Everything that makes ``plan`` unsafe to start, before any device."""
    problems: list[str] = []
    for label, path in (("Certificate", plan.cert_file),
                        ("Intermediate CA", plan.intermediate),
                        ("Root CA", plan.root)):
        if path is None:
            continue
        if not path.is_file():
            problems.append(f"{label} file not found: {path}")
            continue
        if not _SAFE_NAME_RE.match(path.name):
            problems.append(
                f"{label} file name '{path.name}' cannot be used in a device "
                "command — rename it using only letters, digits, '.', '-' and '_'")
        if path.suffix.lower() not in _CERT_SUFFIXES:
            problems.append(
                f"{label} file '{path.name}' is not a .pem, .cer, .crt, .pfx or .p12")
        elif path.stat().st_size == 0:
            problems.append(f"{label} file '{path.name}' is empty")
    for label, path in (("Intermediate CA", plan.intermediate), ("Root CA", plan.root)):
        if path and path.suffix.lower() in _KEY_BUNDLES:
            problems.append(f"{label} must be a certificate, not a key bundle")
    names = [p.name.lower() for p in plan.uploads()]
    if len(set(names)) != len(names):
        problems.append("Two of the files have the same name; they would "
                        "overwrite each other on the device")
    if plan.key_password and re.search(r"\s|[\x00-\x1f\x7f]", plan.key_password):
        problems.append(
            "The private key password contains a space or control character "
            "and cannot be passed to the device on a command line")
    return problems


def reply_problem(reply: str) -> str | None:
    """Why a certificate command's reply does not count as success."""
    error = reply_error(reply)
    if error:
        return error
    for line in reply.splitlines():
        lowered = line.lower()
        if any(word in lowered for word in _FAILURE_WORDS):
            return line.strip()
    return None


def install_certificate(
    host: str,
    username: str,
    password: str,
    plan: CertificatePlan,
    use_key_auth: bool = False,
    on_step: Callable[[str], None] | None = None,
) -> CertificateResult:
    """Upload ``plan``'s files to ``host``, add them and activate CA SSL.

    Stops at the first step that is not known to have worked.  ``SSL CA``
    is sent only after the device accepted the web server certificate.
    Never raises; never puts the key password in a message.
    """

    def say(text: str) -> None:
        if on_step:
            on_step(text)

    uploaded: list[Path] = []
    result = CertificateResult(False, "")
    try:
        for path in plan.uploads():
            say(f"Uploading {path.name}")
            if not sftp_upload(host, username, password, str(path), "/user",
                               use_key_auth=use_key_auth):
                result.detail = f"Upload of {path.name} failed — nothing was changed"
                return result
            uploaded.append(path)

        ssh = CrestronSSH(host, username, password, use_key_auth=use_key_auth)
        ssh.connect()
        at_prompt = True
        try:
            for command, label in plan.steps():
                say(label)
                activating = command.startswith("SSL CA")
                shown = redact_command(command)
                try:
                    reply = ssh.send_command(command, timeout=60 if activating else 30)
                except PromptTimeout:
                    at_prompt = False
                    if activating:
                        result.ssl_changed = True
                        result.detail = (
                            "SSL CA did not return to the prompt — the device may be "
                            "asking for a private key password. Check its SSL mode")
                    else:
                        result.detail = f"No reply to {shown} — SSL mode left unchanged"
                    return result
                except ConnectionLost:
                    at_prompt = False
                    if activating:
                        result.ssl_changed = True
                        result.detail = ("Connection closed while activating SSL — "
                                         "check the device's SSL mode")
                    else:
                        result.detail = (f"Connection lost during {shown} — "
                                         "SSL mode left unchanged")
                    return result

                problem = reply_problem(reply)
                if problem:
                    if activating:
                        result.ssl_changed = True
                        result.detail = f"SSL CA was not accepted: {problem}"
                    else:
                        result.detail = (f"{label} failed: {problem} — "
                                         "SSL mode left unchanged")
                    return result
                if activating:
                    result.ssl_changed = True

            try:
                mode = ssh.send_command("SSL", timeout=15).strip()
            except (PromptTimeout, ConnectionLost):
                at_prompt = False
                mode = ""
            if mode:
                result.notes.append(mode.splitlines()[0].strip())
            result.success = True
            result.detail = "Installed and activated"
            return result
        finally:
            # Typing BYE into a password prompt would answer the prompt.
            ssh.disconnect(send_bye=at_prompt)
    except Exception as exc:
        detail = str(exc) or type(exc).__name__
        if plan.key_password:
            detail = detail.replace(plan.key_password, "****")
        result.detail = detail[:120]
        return result
    finally:
        _remove_uploads(host, username, password, uploaded, plan, use_key_auth, result)


def _remove_uploads(host: str, username: str, password: str,
                    uploaded: list[Path], plan: CertificatePlan,
                    use_key_auth: bool, result: CertificateResult) -> None:
    """Take the uploaded files off the device again, best effort.

    A .pfx/.p12 holds the private key; leaving it in /user leaves the key
    where any account with file access can read it.
    """
    for path in uploaded:
        removed = sftp_remove(host, username, password, f"/user/{path.name}",
                              use_key_auth=use_key_auth)
        if not removed and path.suffix.lower() in _KEY_BUNDLES:
            result.notes.append(
                f"Could not remove {path.name} from /user — it holds the "
                "private key; delete it from the device")
