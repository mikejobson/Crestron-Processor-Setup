"""SSH and SFTP operations for Crestron processors via paramiko.

Crestron processors run a custom CLI shell (not a standard Unix shell).
We must use paramiko's invoke_shell() with channel read/write and prompt
detection — exec_command() will not work.
"""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable, Sequence

import paramiko
from rich.console import Console
from rich.markup import escape
import httpx

from . import hostkeys

# Regex matching the Crestron CLI prompt: MODEL> (e.g., CP4>, MC4>, TSW-1070>)
PROMPT_RE = re.compile(rb"([A-Za-z0-9][-A-Za-z0-9]*[A-Za-z0-9])>")
# Match the prompt at the end of output (possibly with trailing whitespace).
# The prompt always starts a line, so text that merely ends in "word>" — a
# usage line such as "LOAD <filename>" split across two reads — is not one.
PROMPT_END_RE = re.compile(
    rb"(?:^|[\r\n])[ \t]*([A-Za-z0-9][-A-Za-z0-9]*[A-Za-z0-9])>\s*$"
)

# Timeout waiting for prompt responses
DEFAULT_TIMEOUT = 15
CONNECT_TIMEOUT = 10
# How long to wait for the first prompt after logging in
LOGIN_PROMPT_TIMEOUT = 15

# How the console reports a rejected command.  Both forms come from
# crestron_command_reference.md ("ERROR: Bad or Incomplete Command",
# "ERROR: BACnet stack is not running. ...").
_ERROR_LINE_RE = re.compile(r"^\s*ERROR\b", re.IGNORECASE)
_BAD_COMMAND = "bad or incomplete command"


class CrestronError(Exception):
    """Base class for console-session failures."""


class PromptTimeout(CrestronError):
    """No ``MODEL>`` prompt arrived in time, so the reply is incomplete.

    The session is out of step with the device from here on: whatever the
    device sends next belongs to this command, not the next one.  Callers
    should abandon the session rather than send anything else on it.
    """

    def __init__(self, command: str, timeout: float, partial: str = ""):
        self.command = redact_command(command)
        self.timeout = timeout
        self.partial = partial
        super().__init__(
            f"No prompt within {timeout:g}s after '{self.command}'"
        )


class ConnectionLost(CrestronError):
    """The device closed the session while a reply was expected."""


class NotAtPromptError(CrestronError):
    """Logged in, but the console never showed a ``MODEL>`` prompt."""


class FirstBootPromptError(NotAtPromptError):
    """The device asked us to create the first admin account.

    Anything sent now would be taken as the new username or password, so
    the connection is refused instead.
    """


class HostKeyChanged(CrestronError):
    """The device at this address is not the one seen there before.

    Raised before any login is attempted, so nothing — no password, no
    command — has been sent to whatever answered.
    """

    def __init__(self, host: str, got: paramiko.PKey | None = None,
                 expected: paramiko.PKey | None = None):
        self.host = host
        detail = ""
        if got is not None and expected is not None:
            detail = (f" (now {hostkeys.fingerprint(got)}, recorded "
                      f"{hostkeys.fingerprint(expected)})")
        super().__init__(f"{host}: {HOST_KEY_CHANGED_TEXT}{detail}")


HOST_KEY_CHANGED_TEXT = (
    "the SSH host key is not the one recorded for this address, so nothing "
    "was sent. If the device was replaced or factory-restored, forget the "
    "old key (Settings → SSH Host Keys) and try again; if not, something "
    "else is answering on this address"
)


class CommandError(CrestronError):
    """The device answered a command with an error."""

    def __init__(self, command: str, reply: str):
        self.command = redact_command(command)
        self.reply = reply
        super().__init__(f"'{self.command}' was rejected: {reply_error(reply)}")


def reply_error(reply: str) -> str | None:
    """Return the device's error line if ``reply`` reports a failure.

    Returns None for a reply that does not look like an error.  Only the two
    documented forms are recognised — a line starting with ``ERROR`` and
    "Bad or Incomplete Command" — so a normal reply is never misread.
    """
    for line in reply.splitlines():
        stripped = line.strip()
        if _ERROR_LINE_RE.match(stripped) or _BAD_COMMAND in stripped.lower():
            return stripped
    return None


def redact_command(command: str) -> str:
    """Mask the password in a command before it is shown or logged."""
    parts = command.split()
    if not parts:
        return command
    verb = parts[0].upper()
    if verb in ("ADDUSER", "RESETPASSWORD", "SSL"):
        parts = ["-P:****" if p.upper().startswith("-P:") else p for p in parts]
    elif verb.startswith("CERTIF") and len(parts) > 4 and parts[1].upper() == "ADDF":
        # CERTIFICATE ADDF <file> <store> <password>
        parts = parts[:4] + ["****"]
    else:
        return command
    return " ".join(parts)

# ── First-boot probe tuning ───────────────────────────────────────────────── #
# The first-boot check runs against every discovered device, so it is tuned
# for throughput rather than patience: a cheap TCP reachability probe gates
# each expensive handshake, and the whole check is bounded by a per-device
# time budget so one unresponsive device cannot stall a large batch.
# What a login attempt told us.  Callers must not treat "refused" and
# "unreachable" alike: a refused login must never be retried in a loop (every
# retry counts toward the device's lockout), an unreachable one may be.
LOGIN_OK = "ok"
LOGIN_REFUSED = "refused"
LOGIN_UNREACHABLE = "unreachable"
# The address answered with a different host key from the one recorded.
# Like a refusal it is final: asking again will not change the answer.
LOGIN_KEY_CHANGED = "key-changed"


class LoginState(str):
    """A ``LOGIN_*`` value that can also say why a login did not complete.

    It compares equal to the plain constant, so callers test it as before.
    ``reason`` is set only for LOGIN_UNREACHABLE when the device *did* answer
    as an SSH server and the login then ended without a verdict — an SSH
    agent that was not approved in time, a session dropped mid-login.
    """

    reason: str = ""


def _login_state(value: str, reason: str = "") -> LoginState:
    state = LoginState(value)
    state.reason = reason
    return state


def _answered_reason(client: paramiko.SSHClient, exc: Exception,
                     use_key_auth: bool) -> str:
    """Why a login ended without a verdict, if the device answered at all.

    "" when nothing spoke SSH on the address: that is a device that is off,
    unplugged or still starting, and "no answer" describes it.
    """
    try:
        transport = client.get_transport()
    except Exception:
        return ""
    if transport is None or not getattr(transport, "remote_version", ""):
        return ""
    text = " ".join(str(exc).split())
    if not text:
        text = ("the device closed the connection" if isinstance(exc, EOFError)
                else type(exc).__name__)
    if len(text) > 160:
        text = text[:157] + "…"
    if use_key_auth:
        text += ("; if your SSH agent asks for approval (1Password, "
                 "Secretive), approve it and run again")
    return text


def new_client(first_boot: bool = False, probe: bool = False) -> paramiko.SSHClient:
    """An SSHClient that checks the device's host key (see ``hostkeys``).

    Every connection the tool makes starts here.  ``first_boot`` is for the
    session that creates the first account on a factory-fresh device, and
    ``probe`` for one that only looks at the login banner.
    """
    client = paramiko.SSHClient()
    client._crestron_host_key_policy = hostkeys.prepare(
        client, hostkeys.trust_for(first_boot=first_boot, probe=probe))
    return client

PORT_PROBE_TIMEOUT = 1.5        # TCP connect probe before a real handshake
FIRST_BOOT_BUDGET = 10.0        # Per-device wall-clock budget (seconds)
FIRST_BOOT_HTTPS_TIMEOUT = 4.0  # Max time for the web UI check
FIRST_BOOT_SSH_TIMEOUT = 8.0    # Max time for the SSH fallback
FIRST_BOOT_SSH_CONNECT = 4.0    # Max time for the SSH TCP connect alone
FIRST_BOOT_WORKERS = 16         # Devices probed concurrently


class CrestronSSH:
    """Manage an SSH shell session to a Crestron processor."""

    def __init__(self, host: str, username: str, password: str = "",
                 console: Console | None = None,
                 use_key_auth: bool = False):
        self.host = host
        self.username = username
        self.password = password
        self.console = console
        self.use_key_auth = use_key_auth
        self.client: paramiko.SSHClient | None = None
        self.channel: paramiko.Channel | None = None
        self.model: str = ""
        # Set once the model is known, so only this device's prompt matches.
        self._prompt_re: re.Pattern[bytes] | None = None

    def connect(self, timeout: int = CONNECT_TIMEOUT) -> str:
        """Connect and detect the processor model from the prompt.

        If use_key_auth is True, tries SSH agent and key files first.
        Falls back to password authentication if key auth fails.
        Returns the model name (e.g., 'CP4', 'MC4').

        Raises FirstBootPromptError if the device is waiting for the first
        admin account to be created, and NotAtPromptError if no console
        prompt appears — in neither case is it safe to send commands.
        """
        self.client = new_client()
        _connect_client(self.client, self.host, self.username, self.password,
                        timeout=timeout, use_key_auth=self.use_key_auth)
        self.channel = self.client.invoke_shell(width=200, height=50)
        self.channel.settimeout(DEFAULT_TIMEOUT)

        # Read until we get the initial prompt
        try:
            self._read_until_prompt(timeout=LOGIN_PROMPT_TIMEOUT,
                                    stop_markers=(b"username:",))
        except CrestronError as exc:
            seen = exc.partial if isinstance(exc, PromptTimeout) else ""
            self.disconnect(send_bye=False)
            if "username:" in seen.lower():
                raise FirstBootPromptError(
                    f"{self.host} is in first-boot state — create the admin "
                    "account (Provision) before using this"
                ) from None
            raise NotAtPromptError(
                f"Logged in to {self.host} but no console prompt appeared"
            ) from None
        # From here on only this device's own prompt ends a reply.
        self._prompt_re = re.compile(
            rb"(?:^|[\r\n])[ \t]*" + re.escape(self.model.encode()) + rb">\s*$"
        )
        return self.model

    def send_command(self, command: str, timeout: int = DEFAULT_TIMEOUT,
                     label: str = "", check: bool = False) -> str:
        """Send a CLI command and return the response text.

        Waits for the MODEL> prompt after the command output.  Raises
        PromptTimeout if it does not arrive and ConnectionLost if the
        device hangs up first — the reply is never returned half-read.
        With ``check=True`` an error reply raises CommandError.
        """
        if not self.channel:
            raise RuntimeError("Not connected")
        if any(c in command for c in "\r\n\x00"):
            # One line in, one command out: a line break smuggled in through
            # a config value or batch cell would run as a second command.
            raise ValueError("Command contains a line break or NUL")

        if label and self.console:
            self.console.print(f"  --- {label} ---")

        # Drop anything left over from an earlier command so it cannot be
        # mistaken for this one's reply.
        self._drain()

        self.channel.sendall(command.encode() + b"\r")
        raw = self._read_until_prompt(timeout=timeout, command=command)

        # Strip the echoed command from the start and the prompt from the end
        text = raw.decode("ascii", errors="ignore")
        # Remove the echoed command line
        lines = text.splitlines()
        if lines and command.strip().lower() in lines[0].strip().lower():
            lines = lines[1:]
        # Remove trailing prompt line
        if lines and PROMPT_RE.search(lines[-1].encode()):
            lines = lines[:-1]

        response = "\n".join(lines).strip()
        if self.console and response:
            self.console.print(f"    {escape(response)}")
        if check and reply_error(response):
            raise CommandError(command, response)
        return response

    def disconnect(self, send_bye: bool = True) -> None:
        """Send BYE and close the connection.

        Pass ``send_bye=False`` when the session is not at a console prompt,
        where "BYE" would be taken as input to whatever is being asked.
        """
        if self.channel and send_bye:
            try:
                self.channel.sendall(b"BYE\r")
                time.sleep(0.5)
            except Exception:
                pass
        if self.channel:
            try:
                self.channel.close()
            except Exception:
                pass
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
        self.channel = None
        self.client = None

    def _drain(self) -> None:
        """Discard any output already waiting on the channel."""
        if not self.channel:
            return
        while self.channel.recv_ready():
            if not self.channel.recv(4096):
                break

    def _read_until_prompt(self, timeout: float = DEFAULT_TIMEOUT,
                           command: str = "",
                           stop_markers: tuple[bytes, ...] = ()) -> bytes:
        """Read channel output until a MODEL> prompt is found.

        Raises PromptTimeout when the prompt does not arrive, or when one of
        ``stop_markers`` (lower-case) shows up instead, and ConnectionLost if
        the channel closes first.
        """
        if not self.channel:
            raise RuntimeError("Not connected")

        prompt_re = self._prompt_re or PROMPT_END_RE
        deadline = time.monotonic() + timeout
        buf = b""

        while time.monotonic() < deadline:
            if self.channel.recv_ready():
                chunk = self.channel.recv(4096)
                if not chunk:
                    raise ConnectionLost(
                        f"{self.host} closed the session"
                        + (f" during '{redact_command(command)}'" if command else "")
                    )
                buf += chunk
                # Check for prompt at end of buffer
                m = prompt_re.search(buf)
                if m:
                    if not self.model:
                        self.model = m.group(1).decode()
                    return buf
                if stop_markers:
                    lowered = buf.lower()
                    if any(marker in lowered for marker in stop_markers):
                        break
            elif getattr(self.channel, "closed", False):
                raise ConnectionLost(
                    f"{self.host} closed the session"
                    + (f" during '{redact_command(command)}'" if command else "")
                )
            else:
                time.sleep(0.1)

        raise PromptTimeout(command or "connect", timeout,
                            buf.decode("ascii", errors="ignore"))

    def __enter__(self) -> CrestronSSH:
        self.connect()
        return self

    def __exit__(self, *args: object) -> None:
        self.disconnect()


class CrestronFirstBoot:
    """Handle the first-boot account creation flow.

    On first boot, Crestron processors accept SSH as 'crestron' with an
    empty password, then immediately prompt for Username:/Password:/Verify
    to create the initial admin account.
    """

    @staticmethod
    def try_create_account(host: str, new_user: str, new_pass: str,
                           console: Console | None = None) -> bool:
        """Attempt first-boot account creation.

        Returns True if account was created successfully.  Each prompt must
        actually appear before its answer is typed: a password is never sent
        into a session that has not asked for one.
        """
        # An empty answer at Password: would either be refused or, worse,
        # create an administrator with no password.
        if not new_user or not new_pass:
            return False
        if any(c in new_user + new_pass for c in "\r\n\x00"):
            return False

        # In "first-boot" mode a new key is accepted here and takes the
        # place of the old one; otherwise a changed key stops the run
        # before the new administrator password is typed into it.
        client = new_client(first_boot=True)
        try:
            client.connect(
                host, username="crestron", password="",
                timeout=CONNECT_TIMEOUT, look_for_keys=False, allow_agent=False,
            )
        except paramiko.BadHostKeyException as exc:
            client.close()
            raise HostKeyChanged(host, exc.key, exc.expected_key) from None
        except (paramiko.AuthenticationException, paramiko.SSHException, OSError):
            client.close()
            return False
        policy = getattr(client, "_crestron_host_key_policy", None)
        if console and getattr(policy, "replaced", False):
            console.print(
                f"[yellow][WARN][/yellow] {escape(host)} showed a new SSH host "
                "key; accepted because the device is in first-boot state.")

        channel = None
        try:
            channel = client.invoke_shell(width=200, height=50)
            channel.settimeout(30)

            output = _read_until(channel, [b"Username:", b">"], timeout=15)
            if b"username:" not in output.lower():
                # Got a regular prompt — not first boot
                return False

            channel.sendall(new_user.encode() + b"\r")
            _expect(channel, [b"Password:"], timeout=10)

            channel.sendall(new_pass.encode() + b"\r")
            _expect(channel, [b"Verify password:"], timeout=10)

            channel.sendall(new_pass.encode() + b"\r")
            result = _read_until(channel, [b"successfully", b"error", b">"], timeout=15)

            success = b"successfully" in result.lower()
            if success and console:
                console.print(
                    f"[green][OK][/green] Admin account '{escape(new_user)}' created.")
            return success
        except Exception:
            return False
        finally:
            try:
                if channel is not None:
                    channel.close()
            except Exception:
                pass
            client.close()

    @staticmethod
    def check_first_boot(host: str, budget: float = FIRST_BOOT_BUDGET,
                         web_ports: Sequence[int] = ()) -> bool:
        """Quick check whether a processor is in first-boot state.

        Runs in stages, cheapest first, and gives up once ``budget``
        seconds have elapsed:

        1. TCP probe of :443 — skip the web check entirely if it is closed.
        2. HTTPS — on first boot the web UI redirects to /createUser.html.
           A page that loads *without* that redirect is a definitive "already
           provisioned", so no SSH attempt is needed.
        3. The same web check on each of ``web_ports``.  Provisioning moves
           the secure web port, so a device this tool has already set up no
           longer answers on :443; without this stage every such device
           would fall through to stage 4 on every scan.
        4. TCP probe of :22 followed by SSH as crestron/empty password,
           looking for the ``Username:`` prompt.  Only reached when the web
           checks were inconclusive.  On a provisioned device this is a
           failed login, so it is the last resort, never the first.

        Returns True only when first-boot state is positively detected;
        anything unknown or unreachable reads as False, as before.
        """
        deadline = time.monotonic() + max(budget, 1.0)

        def remaining() -> float:
            return deadline - time.monotonic()

        probe = min(PORT_PROBE_TIMEOUT, max(budget / 4, 0.25))

        # Stages 1-3: web UI, factory port first
        for port in dict.fromkeys((443, *web_ports)):
            if not _port_open(host, port, min(probe, max(remaining(), 0.1))):
                continue
            https_timeout = min(FIRST_BOOT_HTTPS_TIMEOUT, remaining())
            if https_timeout <= 0.5:
                break
            if port == 443:
                verdict = _check_first_boot_https(host, timeout=https_timeout)
            else:
                verdict = _check_first_boot_https(host, timeout=https_timeout,
                                                  port=port)
            if verdict is not None:
                return verdict

        # Stage 4: SSH fallback
        ssh_timeout = min(FIRST_BOOT_SSH_TIMEOUT, remaining())
        if ssh_timeout <= 1.0:
            return False
        if not _port_open(host, 22, min(probe, ssh_timeout)):
            return False
        return _check_first_boot_ssh(
            host, timeout=min(FIRST_BOOT_SSH_TIMEOUT, max(remaining(), 1.0))
        )

    @staticmethod
    def check_first_boot_batch(
        hosts: Sequence[str],
        budget: float = FIRST_BOOT_BUDGET,
        max_workers: int = FIRST_BOOT_WORKERS,
        on_result: Callable[[str, bool], None] | None = None,
        web_ports: Sequence[int] = (),
    ) -> dict[str, bool]:
        """Check first-boot state for many hosts concurrently.

        Each host is checked with :meth:`check_first_boot` (so each is
        individually bounded by ``budget``) on a thread pool of at most
        ``max_workers`` threads.  ``on_result`` is invoked from the calling
        thread as each result lands, for progress reporting.

        Hosts that do not finish before the overall deadline are reported as
        False rather than holding up the batch.  ``web_ports`` are extra
        HTTPS ports to try before the SSH fallback (see ``check_first_boot``).
        """
        unique = list(dict.fromkeys(h for h in hosts if h))
        results: dict[str, bool] = {h: False for h in unique}
        if not unique:
            return results

        workers = max(1, min(max_workers, len(unique)))
        # Each host self-limits to `budget`; allow one budget per wave plus
        # slack as a backstop against a thread wedged in a syscall.
        waves = -(-len(unique) // workers)
        overall_deadline = time.monotonic() + budget * waves + 5.0

        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            extra = {"web_ports": tuple(web_ports)} if web_ports else {}
            futures: dict[Future[bool], str] = {
                pool.submit(CrestronFirstBoot.check_first_boot, host, budget,
                            **extra): host
                for host in unique
            }
            pending: set[Future[bool]] = set(futures)
            while pending:
                timeout = overall_deadline - time.monotonic()
                if timeout <= 0:
                    break
                done, pending = wait(pending, timeout=timeout,
                                     return_when="FIRST_COMPLETED")
                if not done:
                    break
                for fut in done:
                    host = futures[fut]
                    try:
                        results[host] = bool(fut.result())
                    except Exception:
                        results[host] = False
                    if on_result:
                        on_result(host, results[host])
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return results


def _port_open(host: str, port: int, timeout: float = PORT_PROBE_TIMEOUT) -> bool:
    """Cheap TCP reachability probe, used to gate expensive handshakes."""
    if timeout <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check_first_boot_ssh(host: str, timeout: float = FIRST_BOOT_SSH_TIMEOUT) -> bool:
    """Look for the first-boot ``Username:`` prompt over SSH.

    ``timeout`` is the total budget for connect, banner, auth and the prompt
    read.  :22 has already been proven open by the caller, so the TCP connect
    gets a short slice and the rest goes to the handshake — Crestron devices
    can be slow to emit their SSH banner, and cutting that short would
    misreport a first-boot device as already provisioned.
    """
    deadline = time.monotonic() + timeout
    # Nothing but the factory login is sent here, and a restored device may
    # have a new key, so this look is neither checked nor recorded.
    client = new_client(probe=True)
    try:
        client.connect(
            host, username="crestron", password="",
            timeout=min(FIRST_BOOT_SSH_CONNECT, timeout),
            banner_timeout=timeout, auth_timeout=timeout,
            look_for_keys=False, allow_agent=False,
        )
    except Exception:
        # Auth failure, unreachable, or a stalled handshake — not first boot
        client.close()
        return False

    try:
        read_timeout = max(deadline - time.monotonic(), 1.0)
        channel = client.invoke_shell(width=200, height=50)
        channel.settimeout(read_timeout)
        output = _read_until(channel, [b"Username:", b">"], timeout=read_timeout)
        is_first_boot = b"Username:" in output
        channel.close()
        return is_first_boot
    except Exception:
        return False
    finally:
        client.close()


# Newer firmware answers "/" with a logon-banner page that is the same on
# every device and sends the browser on from JavaScript:
#     var redirectUrl = "/index_device.html";
_WEB_ONWARD_RE = re.compile(r"""redirectUrl\s*=\s*["'](/[A-Za-z0-9_./-]{1,80})["']""")
_WEB_ONWARD_DEFAULT = "/index_device.html"


def _says_first_boot(resp) -> bool:
    return "createUser" in str(resp.url) or "createUser" in resp.text


def _check_first_boot_https(host: str,
                            timeout: float = FIRST_BOOT_HTTPS_TIMEOUT,
                            port: int = 443) -> bool | None:
    """Probe the web UI for the first-boot page.

    Returns True when the UI redirects to /createUser.html, False when a
    normal page is served (definitively already provisioned), and None when
    the check is inconclusive and the SSH fallback should be tried.

    The web root alone cannot always tell.  Where it is a banner page that
    moves the browser on with JavaScript, the page it moves on to is fetched
    as well: on first boot *that* one redirects to /createUser.html, and on
    a provisioned device to the login page.
    """
    deadline = time.monotonic() + timeout
    connect_timeout = min(timeout, max(PORT_PROBE_TIMEOUT * 2, 1.0))
    base = f"https://{host}" if port == 443 else f"https://{host}:{port}"

    def fetch(path: str):
        left = deadline - time.monotonic()
        if left <= 0.2:
            raise TimeoutError("no time left for the web check")
        return httpx.get(
            base + path,
            verify=False,
            timeout=httpx.Timeout(left, connect=min(left, connect_timeout)),
            follow_redirects=True,
        )

    try:
        root = fetch("/")
        if _says_first_boot(root):
            return True
        onward = _WEB_ONWARD_RE.search(root.text)
    except Exception:
        return None

    try:
        if _says_first_boot(fetch(onward.group(1) if onward else _WEB_ONWARD_DEFAULT)):
            return True
    except Exception:
        if onward:
            # The root was only a banner; the page that decides was not read.
            return None
    # A page served without the first-boot redirect means the device already
    # has an account; an error page tells us nothing.
    return False if root.status_code < 400 else None


def _read_until(channel: paramiko.Channel, markers: list[bytes],
                timeout: int = 10) -> bytes:
    """Read from channel until one of the marker strings is found."""
    deadline = time.time() + timeout
    buf = b""
    markers_lower = [m.lower() for m in markers]

    while time.time() < deadline:
        if channel.recv_ready():
            chunk = channel.recv(4096)
            if not chunk:
                break
            buf += chunk
            buf_lower = buf.lower()
            if any(m in buf_lower for m in markers_lower):
                return buf
        else:
            time.sleep(0.1)
    return buf


def _expect(channel: paramiko.Channel, markers: list[bytes],
            timeout: int = 10) -> bytes:
    """Like ``_read_until``, but raise if none of ``markers`` arrives."""
    buf = _read_until(channel, markers, timeout=timeout)
    lowered = buf.lower()
    if not any(m.lower() in lowered for m in markers):
        raise NotAtPromptError(
            f"expected {markers[0].decode(errors='replace')!r} and did not get it")
    return buf


def _detect_agent_socket() -> str | None:
    """Detect the SSH agent socket, checking ~/.ssh/config IdentityAgent.

    Paramiko only reads SSH_AUTH_SOCK, but many tools (1Password, Secretive)
    configure their agent via IdentityAgent in ~/.ssh/config.  We parse that
    directive and return the socket path if it exists.
    """
    ssh_config_path = Path.home() / ".ssh" / "config"
    if not ssh_config_path.exists():
        return None

    try:
        text = ssh_config_path.read_text(errors="ignore")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("identityagent"):
                # IdentityAgent "~/Library/..." or IdentityAgent ~/Library/...
                parts = stripped.split(None, 1)
                if len(parts) < 2:
                    continue
                sock = parts[1].strip('"').strip("'")
                sock = os.path.expanduser(sock)
                if os.path.exists(sock):
                    return sock
    except Exception:
        pass
    return None


_agent_lock = threading.Lock()
_agent_configured = False


def _use_configured_agent() -> None:
    """Point this process at the agent named in ~/.ssh/config, once.

    paramiko finds the agent only through the SSH_AUTH_SOCK environment
    variable, which belongs to the whole process.  Setting it around each
    connection and putting the old value back, as this once did, raced
    between threads: one connection's restore removed the socket another
    was about to use, and an unset variable was "restored" as an empty one.
    It is now set a single time and left.
    """
    global _agent_configured
    if _agent_configured:
        return
    with _agent_lock:
        if _agent_configured:
            return
        sock = _detect_agent_socket()
        if sock:
            os.environ["SSH_AUTH_SOCK"] = sock
        _agent_configured = True


def _connect_client(
    client: paramiko.SSHClient,
    host: str,
    username: str,
    password: str = "",
    timeout: int = CONNECT_TIMEOUT,
    use_key_auth: bool = False,
) -> None:
    """Connect a paramiko SSHClient, trying key auth first if enabled.

    When use_key_auth is True, detects custom SSH agent sockets (e.g.
    1Password, Secretive) from ~/.ssh/config IdentityAgent directive,
    then tries agent + key file auth before falling back to password.

    An empty password is never offered: a device that rejects the keys would
    count it as one more failed login.  Only an authentication failure falls
    through from keys to the password — a host that cannot be reached is
    reported once, not dialled a second time.

    Raises paramiko.AuthenticationException when the device refused the
    login, HostKeyChanged when it is not the device seen at this address
    before, and any other paramiko/OS error when it could not be reached.
    """
    try:
        _connect_checked(client, host, username, password, timeout, use_key_auth)
    except paramiko.BadHostKeyException as exc:
        raise HostKeyChanged(host, exc.key, exc.expected_key) from None


def _connect_checked(client: paramiko.SSHClient, host: str, username: str,
                     password: str, timeout: int, use_key_auth: bool) -> None:
    if use_key_auth:
        # Point paramiko at a custom agent (1Password, Secretive, etc.)
        _use_configured_agent()

        try:
            client.connect(
                host, username=username, timeout=timeout,
                look_for_keys=True, allow_agent=True,
            )
            return
        except paramiko.AuthenticationException:
            if not password:
                raise
        except paramiko.SSHException as exc:
            # paramiko reports "no key to offer" as a plain SSHException.
            if "no authentication methods" not in str(exc).lower():
                raise
            if not password:
                raise paramiko.AuthenticationException(
                    "no SSH key was available and no password was given"
                ) from exc

    if not password:
        raise paramiko.AuthenticationException("no password was given")

    client.connect(
        host, username=username, password=password,
        timeout=timeout, look_for_keys=False, allow_agent=False,
    )


def sftp_upload(host: str, username: str, password: str,
                local_path: str, remote_dir: str,
                console: Console | None = None,
                use_key_auth: bool = False) -> bool:
    """Upload a file via SFTP to the processor.

    Returns True on success.
    """
    local = Path(local_path).expanduser()
    if not local.exists():
        if console:
            console.print(f"[red][FAIL][/red] Local file not found: {local}")
        return False

    remote_path = f"{remote_dir}/{local.name}"
    client = new_client()

    try:
        _connect_client(client, host, username, password,
                        use_key_auth=use_key_auth)
        sftp = client.open_sftp()

        if console:
            console.print(f"  Uploading {local.name} → {remote_path}")

        sftp.put(str(local), remote_path)
        sftp.close()

        if console:
            console.print(f"[green][OK][/green] Upload complete: {local.name}")
        return True
    except Exception as e:
        if console:
            console.print(f"[red][FAIL][/red] SFTP upload failed: {escape(str(e))}")
        return False
    finally:
        client.close()


def sftp_remove(host: str, username: str, password: str, remote_path: str,
                use_key_auth: bool = False) -> bool:
    """Delete one file from the processor.  True if it is gone afterwards."""
    client = new_client()
    try:
        _connect_client(client, host, username, password,
                        use_key_auth=use_key_auth)
        sftp = client.open_sftp()
        try:
            sftp.remove(remote_path)
        except FileNotFoundError:
            pass  # already gone, e.g. consumed by the command that used it
        finally:
            sftp.close()
        return True
    except Exception:
        return False
    finally:
        client.close()


def probe_login(host: str, username: str, password: str,
                timeout: int = 5,
                use_key_auth: bool = False) -> str:
    """Try one login and say what happened.

    Returns LOGIN_OK, LOGIN_REFUSED (the device answered and rejected the
    credentials), LOGIN_KEY_CHANGED (the host key is not the one recorded,
    so no login was attempted) or LOGIN_UNREACHABLE (the login got no
    verdict).  A caller that polls may only repeat LOGIN_UNREACHABLE.

    The value is a LoginState: when the device answered as an SSH server and
    the login still got no verdict, its ``reason`` says what went wrong.
    """
    client = new_client()
    try:
        _connect_client(client, host, username, password,
                        timeout=timeout, use_key_auth=use_key_auth)
        return _login_state(LOGIN_OK)
    except paramiko.AuthenticationException:
        return _login_state(LOGIN_REFUSED)
    except HostKeyChanged:
        return _login_state(LOGIN_KEY_CHANGED)
    except Exception as exc:
        return _login_state(LOGIN_UNREACHABLE,
                            _answered_reason(client, exc, use_key_auth))
    finally:
        client.close()


def check_ssh_ready(host: str, username: str, password: str,
                    timeout: int = 5,
                    use_key_auth: bool = False) -> bool:
    """Quick check if SSH is accepting connections and login works."""
    return probe_login(host, username, password, timeout=timeout,
                       use_key_auth=use_key_auth) == LOGIN_OK


def sftp_download(host: str, username: str, password: str,
                  remote_path: str, local_dir: str,
                  console: Console | None = None,
                  use_key_auth: bool = False) -> Path | None:
    """Download a file via SFTP from the processor.

    Returns the local Path on success, or None on failure.
    """
    local_dest = Path(local_dir).expanduser()
    local_dest.mkdir(parents=True, exist_ok=True)
    filename = remote_path.rstrip("/").split("/")[-1]
    local_file = local_dest / filename

    client = new_client()

    try:
        _connect_client(client, host, username, password,
                        use_key_auth=use_key_auth)
        sftp = client.open_sftp()

        if console:
            console.print(f"  Downloading {remote_path} → {local_file}")

        sftp.get(remote_path, str(local_file))
        sftp.close()

        if console:
            console.print(f"[green][OK][/green] Downloaded: {filename}")
        return local_file
    except Exception as e:
        if console:
            console.print(f"[red][FAIL][/red] SFTP download failed: {escape(str(e))}")
        return None
    finally:
        client.close()

