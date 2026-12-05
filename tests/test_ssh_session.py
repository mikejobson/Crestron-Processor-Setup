"""Tests for the console session: prompt detection, timeouts, error replies.

Everything runs against a scripted fake channel — no device, no network.
"""

from __future__ import annotations

import time

import pytest

from crestron_setup import provisioning, ssh
from crestron_setup.models import CommonSettings, Config, Device
from crestron_setup.ssh import (
    CommandError,
    ConnectionLost,
    CrestronSSH,
    FirstBootPromptError,
    NotAtPromptError,
    PromptTimeout,
    redact_command,
    reply_error,
)


class FakeChannel:
    """A channel whose replies are scripted per command sent.

    ``script`` is a list of ``(delay_seconds, reply_bytes)``; each
    ``sendall`` schedules the next entry.  ``b""`` means the device hung up.
    """

    def __init__(self, script=(), banner: bytes = b""):
        self.script = list(script)
        self.pending: list[tuple[float, bytes]] = []
        self.sent: list[bytes] = []
        self.closed = False
        if banner:
            self.pending.append((time.monotonic(), banner))

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)
        if self.script:
            delay, reply = self.script.pop(0)
            self.pending.append((time.monotonic() + delay, reply))

    def recv_ready(self) -> bool:
        return any(due <= time.monotonic() for due, _ in self.pending)

    def recv(self, _size: int) -> bytes:
        for i, (due, data) in enumerate(self.pending):
            if due <= time.monotonic():
                del self.pending[i]
                return data
        return b""

    def settimeout(self, _timeout) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def session(script=(), model: str = "MC4") -> tuple[CrestronSSH, FakeChannel]:
    """A CrestronSSH already 'connected' to a fake channel."""
    conn = CrestronSSH("device.test", "admin", "pw")
    channel = FakeChannel(script)
    conn.channel = channel
    conn.model = model
    return conn, channel


# ── reply classification ──────────────────────────────────────────────── #


@pytest.mark.parametrize("reply", [
    "ERROR: Bad or Incomplete Command",
    "  error: BACnet stack is not running. Command unavailable..",
    "Bad or Incomplete Command",
    "some preamble\nERROR: no such user",
])
def test_error_replies_are_recognised(reply):
    assert reply_error(reply)


@pytest.mark.parametrize("reply", [
    "",
    "timezone set to GMT Standard Time",
    "SUCCESS: FIPS mode disabled. Reboot to take effect.",
    "New Webserver port number = 8080.",
    # The word appearing mid-line is not an error report.
    "Last error count: 0",
    "No errors logged",
])
def test_normal_replies_are_not_errors(reply):
    assert reply_error(reply) is None


@pytest.mark.parametrize("command, expected", [
    ("ADDUSER -N:alice -P:s3cret", "ADDUSER -N:alice -P:****"),
    ("RESETPASSWORD -N:alice -P:s3cret", "RESETPASSWORD -N:alice -P:****"),
    ("SSL CA -P:s3cret", "SSL CA -P:****"),
    ("CERTIFICATE ADDF site.pfx WEBSERVER s3cret", "CERTIFICATE ADDF site.pfx WEBSERVER ****"),
    # -P: is a program number here, not a password.
    ("PROGLOAD -P:01", "PROGLOAD -P:01"),
    ("TIMEZONE 33", "TIMEZONE 33"),
])
def test_passwords_are_masked_in_commands(command, expected):
    assert redact_command(command) == expected


def test_command_error_never_carries_the_password():
    err = CommandError("ADDUSER -N:alice -P:s3cret", "ERROR: user exists")
    assert "s3cret" not in str(err)
    assert "user exists" in str(err)


# ── send_command ──────────────────────────────────────────────────────── #


def test_reply_is_returned_without_echo_or_prompt():
    conn, _ = session([(0, b"TIMEZONE 33\r\ntimezone set to GMT Standard Time\r\n\r\nMC4>")])
    assert conn.send_command("TIMEZONE 33") == "timezone set to GMT Standard Time"


def test_missing_prompt_raises_instead_of_returning_a_partial_reply():
    conn, _ = session([(0, b"WEBPORT 8080\r\nWeb server is currently on, restarting")])
    with pytest.raises(PromptTimeout) as excinfo:
        conn.send_command("WEBPORT 8080", timeout=0.3)
    assert "restarting" in excinfo.value.partial


def test_silence_raises_a_timeout():
    conn, _ = session([])
    with pytest.raises(PromptTimeout):
        conn.send_command("VER -V", timeout=0.3)


def test_a_late_reply_is_not_mistaken_for_the_next_commands_reply():
    conn, channel = session()
    # A reply to an earlier command that only lands now.
    channel.pending.append((time.monotonic(), b"New Webserver port number = 8080.\r\n\r\nMC4>"))
    channel.script = [(0, b"VER -V\r\n PUF: 2.8006.00284.01\r\n\r\nMC4>")]
    reply = conn.send_command("VER -V")
    assert "PUF: 2.8006.00284.01" in reply
    assert "Webserver" not in reply


def test_text_ending_in_an_angle_bracket_is_not_a_prompt():
    conn, channel = session()
    conn.model = ""  # as during the first read, before the model is known
    channel.script = [(0, b"HELP LOAD\r\nusage: LOAD <filename>")]
    channel.pending.append((time.monotonic() + 0.2, b"\r\n\r\nMC4>"))
    reply = conn.send_command("HELP LOAD", timeout=2)
    assert reply == "usage: LOAD <filename>"
    assert conn.model == "MC4"


def test_device_hanging_up_is_reported_as_a_lost_connection():
    conn, _ = session([(0, b"")])
    with pytest.raises(ConnectionLost):
        conn.send_command("REBOOT", timeout=1)


def test_check_raises_on_an_error_reply():
    conn, _ = session([(0, b"FIPSMODE ON\r\nERROR: Bad or Incomplete Command\r\n\r\nMC4>")])
    with pytest.raises(CommandError) as excinfo:
        conn.send_command("FIPSMODE ON", check=True)
    assert "Bad or Incomplete" in str(excinfo.value)


def test_error_reply_is_returned_when_not_checking():
    conn, _ = session([(0, b"FIPSMODE ON\r\nERROR: Bad or Incomplete Command\r\n\r\nMC4>")])
    assert "ERROR" in conn.send_command("FIPSMODE ON")


@pytest.mark.parametrize("command", ["TIMEZONE 33\rRESTORE", "HOSTNAME a\nREBOOT", "X\x00Y"])
def test_a_line_break_in_a_command_is_refused_before_sending(command):
    conn, channel = session()
    with pytest.raises(ValueError):
        conn.send_command(command)
    assert channel.sent == []


# ── connect ───────────────────────────────────────────────────────────── #


class FakeClient:
    def __init__(self, channel):
        self._channel = channel
        self.closed = False

    def set_missing_host_key_policy(self, _policy):
        pass

    def get_host_keys(self):
        return ssh.paramiko.HostKeys()

    def invoke_shell(self, **_kwargs):
        return self._channel

    def close(self):
        self.closed = True


def connect_to(monkeypatch, banner: bytes) -> tuple[CrestronSSH, FakeChannel]:
    channel = FakeChannel(banner=banner)
    monkeypatch.setattr(ssh.paramiko, "SSHClient", lambda: FakeClient(channel))
    monkeypatch.setattr(ssh, "_connect_client", lambda *a, **k: None)
    monkeypatch.setattr(ssh, "LOGIN_PROMPT_TIMEOUT", 0.4)
    monkeypatch.setattr(ssh.time, "sleep", lambda _s: None)
    return CrestronSSH("device.test", "admin", "pw"), channel


def test_connect_reads_the_model_from_the_prompt(monkeypatch):
    conn, _ = connect_to(monkeypatch, b"\r\nCP4N Control Console\r\n\r\nCP4N>")
    assert conn.connect() == "CP4N"


def test_only_the_devices_own_prompt_ends_a_reply_after_connect(monkeypatch):
    conn, channel = connect_to(monkeypatch, b"\r\nMC4 Control Console\r\n\r\nMC4>")
    conn.connect()
    channel.script = [(0, b"IPT\r\nGateway>")]
    channel.pending.append((time.monotonic() + 0.1, b" online\r\n\r\nMC4>"))
    assert conn.send_command("IPT", timeout=2) == "Gateway> online"
    assert conn.model == "MC4"


def test_connect_refuses_a_first_boot_prompt_and_sends_nothing(monkeypatch):
    conn, channel = connect_to(
        monkeypatch, b"Please create a local administrator account.\r\nUsername: ")
    with pytest.raises(FirstBootPromptError):
        conn.connect()
    # Not even BYE: it would be taken as the new username.
    assert channel.sent == []
    assert conn.channel is None


def test_connect_fails_when_no_prompt_appears(monkeypatch):
    conn, channel = connect_to(monkeypatch, b"\r\nsome banner with no prompt\r\n")
    with pytest.raises(NotAtPromptError):
        conn.connect()
    assert channel.sent == []


# ── callers report what the device said ───────────────────────────────── #


class ScriptedSSH:
    """Stands in for CrestronSSH; replies come from a {command prefix: reply} map."""

    def __init__(self, replies=None, model="CP4"):
        self.replies = replies or {}
        self.model = model
        self.sent: list[str] = []

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def send_command(self, cmd, timeout=None, label="", check=False):
        self.sent.append(cmd)
        reply = next((r for prefix, r in self.replies.items()
                      if cmd.upper().startswith(prefix)), "")
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_bulk_push_fails_when_the_device_rejects_a_command(monkeypatch):
    fake = ScriptedSSH({"FIPSMODE": "ERROR: Bad or Incomplete Command"})
    monkeypatch.setattr(provisioning, "CrestronSSH", fake)
    result = provisioning.apply_common_settings(
        Device(ip="10.0.0.5"), "admin", "pw",
        CommonSettings(fips_mode="ON", web_port=8080), Config())
    assert not result.success
    assert "1 of 2 rejected" in result.detail
    assert "FIPSMODE" in result.detail
    # The independent setting was still sent.
    assert fake.sent == ["WEBPORT 8080", "FIPSMODE ON"]


def test_bulk_push_treats_a_failed_time_sync_as_a_warning(monkeypatch):
    fake = ScriptedSSH({"SNTP SYNC": "ERROR: sync failed"})
    monkeypatch.setattr(provisioning, "CrestronSSH", fake)
    result = provisioning.apply_common_settings(
        Device(ip="10.0.0.5"), "admin", "pw",
        CommonSettings(sync_time=True, timezone="33"), Config())
    assert result.success
    assert "warning" in result.detail


def test_bulk_push_fails_on_a_timeout(monkeypatch):
    fake = ScriptedSSH({"WEBPORT": PromptTimeout("WEBPORT 8080", 90)})
    monkeypatch.setattr(provisioning, "CrestronSSH", fake)
    result = provisioning.apply_common_settings(
        Device(ip="10.0.0.5"), "admin", "pw",
        CommonSettings(web_port=8080, secure_web_port=8443), Config())
    assert not result.success
    assert "No prompt" in result.detail
    # Nothing more is sent on a session that is out of step.
    assert fake.sent == ["WEBPORT 8080"]


@pytest.fixture
def provision(monkeypatch):
    """Run provision_device headlessly with every network boundary stubbed."""
    monkeypatch.setattr(provisioning, "_login_state", lambda *a, **k: "ok")
    monkeypatch.setattr(provisioning, "_resolve_pubkey", lambda _p: None)
    monkeypatch.setattr(provisioning.time, "sleep", lambda _s: None)

    def _run(fake, device=None, **kwargs):
        monkeypatch.setattr(provisioning, "CrestronSSH", fake)
        kwargs.setdefault("skip_firmware", True)
        kwargs.setdefault("skip_reboot", True)
        return provisioning.provision_device(
            device or Device(ip="10.0.0.5"), "admin", "pw", Config(), None,
            headless=True, **kwargs)

    return _run


def test_provisioning_fails_when_a_setting_is_rejected(provision):
    fake = ScriptedSSH({"WEBPORT": "ERROR: Bad or Incomplete Command",
                        "VER": " PUF: 2.8006.00284.01"})
    success, tracker, results = provision(fake)
    assert not success
    assert tracker.statuses[2] == "fail"
    assert "WEBPORT" in results["rejected_commands"]
    # Every remaining setting was still attempted, then the run stopped.
    assert "FIPSMODE OFF" in fake.sent
    assert tracker.statuses[3:] == ["pending", "pending", "pending"]


def test_provisioning_reports_a_failed_time_sync_as_a_warning(provision):
    fake = ScriptedSSH({"SNTP SYNC": "ERROR: sync failed", "VER": " PUF: 2.8006.00284.01"})
    success, tracker, results = provision(fake)
    assert success
    assert "warning" in tracker.details[2]
    assert "SNTP" in results["warnings"]


def test_provisioning_stops_at_the_first_timeout(provision):
    fake = ScriptedSSH({"SECUREWEBPORT": PromptTimeout("SECUREWEBPORT 8443", 90)})
    success, tracker, _ = provision(fake)
    assert not success
    assert tracker.statuses[2] == "fail"
    assert fake.sent[-1] == "SECUREWEBPORT 8443"


def test_a_rejected_static_address_never_reaches_dhcp_off(provision):
    from crestron_setup.models import NetworkConfig

    fake = ScriptedSSH({"IPADDRESS": "ERROR: Bad or Incomplete Command",
                        "VER": " PUF: 2.8006.00284.01"})
    device = Device(ip="10.0.0.5", network=NetworkConfig(
        mode="static", ip_address="10.0.0.300", gateway="10.0.0.1"))
    success, tracker, _ = provision(fake, device=device)
    assert not success
    assert tracker.statuses[3] == "fail"
    assert not any(cmd.startswith("DHCP") for cmd in fake.sent)


def test_losing_the_session_on_dhcp_off_is_expected(provision):
    from crestron_setup.models import NetworkConfig

    fake = ScriptedSSH({"DHCP": ConnectionLost("gone"), "VER": " PUF: 2.8006.00284.01"})
    device = Device(ip="10.0.0.5", network=NetworkConfig(
        mode="static", ip_address="10.0.0.50", gateway="10.0.0.1"))
    success, tracker, _ = provision(fake, device=device)
    assert success
    assert tracker.statuses[3] == "ok"
    assert "IPCONFIG /ALL" not in fake.sent
