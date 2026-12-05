"""Tests for login handling: nothing here may cost a device a failed login
it did not need to spend.  No device, no network.
"""

from __future__ import annotations

import time

import paramiko
import pytest

from crestron_setup import provisioning, ssh
from crestron_setup.models import SKIP, Config, Device, Profile
from crestron_setup.provisioning import (
    _establish_account,
    _StepTracker,
    first_boot_web_ports,
)
from crestron_setup.ssh import (
    LOGIN_OK,
    LOGIN_REFUSED,
    LOGIN_UNREACHABLE,
    CrestronFirstBoot,
    probe_login,
)


class RecordingClient:
    """Stand-in for paramiko.SSHClient; ``outcomes`` are raised in turn."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []
        self.closed = False

    def set_missing_host_key_policy(self, _policy):
        pass

    def connect(self, host, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def no_agent_lookup(monkeypatch):
    monkeypatch.setattr(ssh, "_detect_agent_socket", lambda: None)


# ── _connect_client ───────────────────────────────────────────────────── #


def test_an_empty_password_is_never_offered():
    client = RecordingClient()
    with pytest.raises(paramiko.AuthenticationException):
        ssh._connect_client(client, "h", "admin", "")
    assert client.calls == [], "the device was contacted with an empty password"


def test_rejected_keys_with_no_password_stop_there():
    client = RecordingClient(paramiko.AuthenticationException("no"))
    with pytest.raises(paramiko.AuthenticationException):
        ssh._connect_client(client, "h", "admin", "", use_key_auth=True)
    assert len(client.calls) == 1
    assert "password" not in client.calls[0]


def test_rejected_keys_fall_back_to_the_password_once():
    client = RecordingClient(paramiko.AuthenticationException("no"))
    ssh._connect_client(client, "h", "admin", "pw", use_key_auth=True)
    assert len(client.calls) == 2
    assert client.calls[1]["password"] == "pw"
    assert client.calls[1]["look_for_keys"] is False


def test_having_no_key_to_offer_falls_back_to_the_password():
    client = RecordingClient(
        paramiko.SSHException("No authentication methods available"))
    ssh._connect_client(client, "h", "admin", "pw", use_key_auth=True)
    assert len(client.calls) == 2


def test_having_no_key_and_no_password_is_an_authentication_failure():
    client = RecordingClient(
        paramiko.SSHException("No authentication methods available"))
    with pytest.raises(paramiko.AuthenticationException):
        ssh._connect_client(client, "h", "admin", "", use_key_auth=True)
    assert len(client.calls) == 1


@pytest.mark.parametrize("error", [
    OSError("no route to host"),
    TimeoutError("timed out"),
    paramiko.SSHException("Error reading SSH protocol banner"),
])
def test_an_unreachable_host_is_not_dialled_a_second_time(error):
    client = RecordingClient(error)
    with pytest.raises(type(error)):
        ssh._connect_client(client, "h", "admin", "pw", use_key_auth=True)
    assert len(client.calls) == 1


# ── probe_login ───────────────────────────────────────────────────────── #


@pytest.mark.parametrize("outcome, expected", [
    (None, LOGIN_OK),
    (paramiko.AuthenticationException("bad"), LOGIN_REFUSED),
    (paramiko.BadAuthenticationType("bad", ["publickey"]), LOGIN_REFUSED),
    (OSError("unreachable"), LOGIN_UNREACHABLE),
    (paramiko.SSHException("banner"), LOGIN_UNREACHABLE),
])
def test_probe_login_tells_refused_from_unreachable(monkeypatch, outcome, expected):
    client = RecordingClient(outcome)
    monkeypatch.setattr(ssh.paramiko, "SSHClient", lambda: client)
    assert probe_login("h", "admin", "pw") == expected
    assert client.closed


# ── first-boot check on a moved web port ──────────────────────────────── #


class Page:
    def __init__(self, url, text="", status_code=200):
        self.url, self.text, self.status_code = url, text, status_code


def test_a_provisioned_device_on_a_moved_port_is_not_logged_into(monkeypatch):
    """443 closed, 8443 serving the login page: provisioned, and no SSH."""
    fetched, ssh_calls = [], []

    def get(url, **kwargs):
        fetched.append(url)
        return Page(url, "<html>login</html>")

    monkeypatch.setattr(ssh.httpx, "get", get)
    monkeypatch.setattr(ssh, "_port_open",
                        lambda host, port, timeout=1.0: port in (22, 8443))
    monkeypatch.setattr(ssh, "_check_first_boot_ssh",
                        lambda *a, **k: ssh_calls.append(1) or False)

    assert CrestronFirstBoot.check_first_boot("h", web_ports=(8443,)) is False
    assert fetched == ["https://h:8443/"]
    assert not ssh_calls, "logged in as crestron on a provisioned device"


def test_the_factory_port_is_still_checked_first(monkeypatch):
    fetched = []

    def get(url, **kwargs):
        fetched.append(url)
        return Page("https://h/createUser.html")

    monkeypatch.setattr(ssh.httpx, "get", get)
    monkeypatch.setattr(ssh, "_port_open", lambda host, port, timeout=1.0: True)
    assert CrestronFirstBoot.check_first_boot("h", web_ports=(8443, 443)) is True
    assert fetched == ["https://h/"]


def test_the_batch_check_passes_the_web_ports_on(monkeypatch):
    seen = {}

    def check(host, budget=1.0, web_ports=()):
        seen[host] = web_ports
        return False

    monkeypatch.setattr(CrestronFirstBoot, "check_first_boot", staticmethod(check))
    CrestronFirstBoot.check_first_boot_batch(["a", "b"], budget=1.0,
                                             web_ports=[8443])
    assert seen == {"a": (8443,), "b": (8443,)}


def test_web_ports_come_from_the_config_and_its_profiles():
    config = Config(secure_web_port=8443)
    config.profiles["a"] = Profile(secure_web_port=9443)
    config.profiles["b"] = Profile(secure_web_port=SKIP)
    config.profiles["c"] = Profile(secure_web_port=443)
    config.profiles["d"] = Profile()
    assert first_boot_web_ports(config) == (8443, 9443)
    assert first_boot_web_ports(Config(secure_web_port=443)) == ()


# ── account creation ──────────────────────────────────────────────────── #


class PromptChannel:
    """Replies with the next scripted prompt each time something is typed."""

    def __init__(self, banner: bytes, replies):
        self.inbox = [banner]
        self.replies = list(replies)
        self.sent: list[bytes] = []

    def settimeout(self, _t):
        pass

    def recv_ready(self):
        return bool(self.inbox)

    def recv(self, _n):
        return self.inbox.pop(0)

    def sendall(self, data):
        self.sent.append(data)
        if self.replies:
            self.inbox.append(self.replies.pop(0))

    def close(self):
        pass


class ShellClient(RecordingClient):
    def __init__(self, channel):
        super().__init__()
        self.channel = channel

    def invoke_shell(self, **kwargs):
        return self.channel


@pytest.fixture
def first_boot_shell(monkeypatch):
    monkeypatch.setattr(ssh.time, "sleep", lambda _s: None)

    def _make(banner, replies):
        channel = PromptChannel(banner, replies)
        client = ShellClient(channel)
        monkeypatch.setattr(ssh.paramiko, "SSHClient", lambda: client)
        return channel, client

    return _make


def test_the_account_is_created_when_every_prompt_appears(first_boot_shell):
    channel, _ = first_boot_shell(
        b"Please create a local administrator account.\r\nUsername: ",
        [b"Password: ", b"Verify password: ", b"User successfully created\r\nMC4>"])
    assert CrestronFirstBoot.try_create_account("h", "admin", "S3cret!") is True
    assert channel.sent == [b"admin\r", b"S3cret!\r", b"S3cret!\r"]


def test_the_password_is_not_typed_if_it_was_not_asked_for(monkeypatch, first_boot_shell):
    # Make the wait for "Password:" end at once instead of after 10 s.
    monkeypatch.setattr(ssh, "_read_until", _instant_read_until)
    channel, _ = first_boot_shell(b"Username: ", [b"ERROR: invalid user name\r\n"])
    assert CrestronFirstBoot.try_create_account("h", "admin", "S3cret!") is False
    assert channel.sent == [b"admin\r"], "password typed into the wrong prompt"


def _instant_read_until(channel, markers, timeout=10):
    buf = b""
    while channel.recv_ready():
        buf += channel.recv(4096)
    return buf


def test_a_device_that_is_already_set_up_is_left_alone(first_boot_shell):
    channel, _ = first_boot_shell(b"MC4>", [])
    assert CrestronFirstBoot.try_create_account("h", "admin", "S3cret!") is False
    assert channel.sent == []


@pytest.mark.parametrize("user, password", [
    ("admin", ""), ("", "pw"), ("admin", "pw\rREBOOT"), ("ad\nmin", "pw"),
])
def test_an_unusable_account_is_refused_before_connecting(monkeypatch, user, password):
    def explode():
        raise AssertionError("connected to the device")

    monkeypatch.setattr(ssh.paramiko, "SSHClient", explode)
    assert CrestronFirstBoot.try_create_account("h", user, password) is False


# ── phase 1 ───────────────────────────────────────────────────────────── #


@pytest.fixture
def phase1(monkeypatch):
    """Run _establish_account and count every contact with the device."""
    calls = {"login": 0, "first_boot": 0, "create": 0}

    def _run(logins, first_boot=False, created=False, device=None, password="pw"):
        states = list(logins)

        def login(*a, **k):
            calls["login"] += 1
            return states.pop(0)

        def check(host, budget=1.0, web_ports=()):
            calls["first_boot"] += 1
            return first_boot

        def create(host, user, pw):
            calls["create"] += 1
            return created

        monkeypatch.setattr(provisioning, "_login_state", login)
        monkeypatch.setattr(CrestronFirstBoot, "check_first_boot", staticmethod(check))
        monkeypatch.setattr(CrestronFirstBoot, "try_create_account", staticmethod(create))
        result = _establish_account("h", device or Device(ip="h"), "admin",
                                    password, Config())
        return result, calls

    return _run


def test_a_good_login_needs_nothing_else(phase1):
    result, calls = phase1([LOGIN_OK])
    assert result.ok
    assert calls == {"login": 1, "first_boot": 0, "create": 0}


def test_a_refused_login_is_tried_once_and_no_account_is_guessed_at(phase1):
    result, calls = phase1([LOGIN_REFUSED], first_boot=False)
    assert not result.ok
    assert "refused" in result.detail
    assert calls == {"login": 1, "first_boot": 1, "create": 0}


def test_an_unreachable_device_is_not_probed_further(phase1):
    result, calls = phase1([LOGIN_UNREACHABLE])
    assert not result.ok
    assert "No SSH answer" in result.detail
    assert calls == {"login": 1, "first_boot": 0, "create": 0}


def test_a_device_already_checked_is_not_checked_again(phase1):
    device = Device(ip="h", first_boot_checked=True)
    result, calls = phase1([LOGIN_REFUSED], first_boot=True, device=device)
    assert not result.ok
    assert calls == {"login": 1, "first_boot": 0, "create": 0}


def test_a_refused_login_on_a_first_boot_device_creates_the_account(phase1):
    result, calls = phase1([LOGIN_REFUSED], first_boot=True, created=True)
    assert result.ok and "created" in result.detail
    assert calls == {"login": 1, "first_boot": 1, "create": 1}


def test_a_known_first_boot_device_goes_straight_to_creation(phase1):
    result, calls = phase1([], created=True, device=Device(ip="h", is_first_boot=True))
    assert result.ok
    assert calls == {"login": 0, "first_boot": 0, "create": 1}


def test_no_account_is_created_with_an_empty_password(phase1):
    result, calls = phase1([], device=Device(ip="h", is_first_boot=True), password="")
    assert not result.ok
    assert "password is required" in result.detail
    assert calls["create"] == 0


def test_an_account_that_already_exists_is_accepted(phase1):
    result, calls = phase1([LOGIN_OK], created=False,
                           device=Device(ip="h", is_first_boot=True))
    assert result.ok and "already exists" in result.detail
    assert calls == {"login": 1, "first_boot": 0, "create": 1}


def test_a_failed_creation_ends_after_one_login(phase1):
    result, calls = phase1([LOGIN_REFUSED], created=False,
                           device=Device(ip="h", is_first_boot=True))
    assert not result.ok
    assert calls["login"] == 1


# ── waiting for a reboot ──────────────────────────────────────────────── #


class _Live:
    def update(self, _t):
        pass


def _wait(monkeypatch, states):
    logins = []

    def login(*a, **k):
        logins.append(1)
        return states.pop(0) if states else LOGIN_UNREACHABLE

    monkeypatch.setattr(provisioning.time, "sleep", lambda _s: None)
    monkeypatch.setattr(provisioning, "_ping", lambda _h: True)
    monkeypatch.setattr(provisioning, "_login_state", login)
    tracker = _StepTracker("h", ["Reboot"])
    ok = provisioning._wait_for_reboot("h", "admin", "pw", tracker, 0, _Live())
    return ok, tracker, len(logins)


def test_the_reboot_wait_stops_at_a_refused_login(monkeypatch):
    ok, tracker, logins = _wait(monkeypatch, [LOGIN_REFUSED])
    assert not ok
    assert logins == 1, "a refused login was polled"
    assert "refused" in tracker.details[0]


def test_the_reboot_wait_keeps_polling_while_ssh_is_down(monkeypatch):
    ok, tracker, logins = _wait(
        monkeypatch, [LOGIN_UNREACHABLE, LOGIN_UNREACHABLE, LOGIN_OK])
    assert ok
    assert logins == 3


def test_provisioning_stops_polling_a_refused_login_after_reboot(monkeypatch):
    states = [LOGIN_OK, LOGIN_REFUSED]
    logins = []

    def login(*a, **k):
        logins.append(1)
        return states.pop(0) if states else LOGIN_REFUSED

    class Shell:
        model = "MC4"
        channel = type("C", (), {"sendall": lambda self, data: None})()

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def send_command(self, cmd, timeout=None, label="", check=False):
            return " PUF: 2.8006.00284.01" if cmd.startswith("VER") else ""

    monkeypatch.setattr(provisioning, "_login_state", login)
    monkeypatch.setattr(provisioning, "_resolve_pubkey", lambda _p: None)
    monkeypatch.setattr(provisioning, "_ping", lambda _h: True)
    monkeypatch.setattr(provisioning.time, "sleep", lambda _s: None)
    monkeypatch.setattr(provisioning, "CrestronSSH", Shell)

    start = time.monotonic()
    success, tracker, _ = provisioning.provision_device(
        Device(ip="10.0.0.5"), "admin", "pw", Config(), None,
        headless=True, skip_firmware=True)
    assert not success
    assert tracker.statuses[4] == "fail" and "refused" in tracker.details[4]
    assert len(logins) == 2, "the refused login was retried"
    assert time.monotonic() - start < 10
