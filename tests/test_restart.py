"""Tests for restarts: a reboot or a factory restore is only reported once
the device has been seen to go away and come back in the expected state.

Time is faked, so the waits cost nothing and nothing is contacted.
"""

from __future__ import annotations

import pytest

from crestron_setup import provisioning
from crestron_setup.models import Config, Device
from crestron_setup.provisioning import RESTORE_PHASE_NAMES, _StepTracker
from crestron_setup.ssh import (
    LOGIN_OK,
    LOGIN_REFUSED,
    LOGIN_UNREACHABLE,
    CommandError,
    ConnectionLost,
    CrestronFirstBoot,
    PromptTimeout,
)


class _Live:
    def update(self, _t):
        pass


class World:
    """A fake device on a fake clock.

    ``down`` is a list of (from, until) windows, in seconds after the
    restart command, during which the device does not answer.
    """

    def __init__(self, monkeypatch, down=((5, 60),), login=LOGIN_OK):
        self.now = 0.0
        self.down = list(down)
        self.login = login
        self.logins = 0
        monkeypatch.setattr(provisioning, "_clock", lambda: self.now)
        monkeypatch.setattr(provisioning.time, "sleep", self.sleep)
        monkeypatch.setattr(provisioning, "_is_up", self.is_up)
        monkeypatch.setattr(provisioning, "_login_state", self.login_state)

    def sleep(self, seconds):
        self.now += seconds

    def is_up(self, _host):
        return not any(start <= self.now < end for start, end in self.down)

    def login_state(self, *a, **k):
        self.logins += 1
        return self.login(self.now) if callable(self.login) else self.login


def wait(world, **kwargs):
    tracker = _StepTracker("h", ["Reboot"])
    ok = provisioning._await_restart("h", "admin", "pw", tracker, 0, _Live(), **kwargs)
    return ok, tracker


# ── waiting ───────────────────────────────────────────────────────────── #


def test_a_restart_is_a_device_going_away_and_coming_back(monkeypatch):
    world = World(monkeypatch, down=[(5, 60)])
    ok, tracker = wait(world)
    assert ok
    assert "Back online after" in tracker.details[0]
    assert world.now >= 60
    assert world.logins == 1


def test_a_device_that_never_goes_offline_did_not_restart(monkeypatch):
    world = World(monkeypatch, down=[])
    ok, tracker = wait(world)
    assert not ok
    assert "did not restart" in tracker.details[0]
    assert world.logins == 0, "logged in to a device that never restarted"


def test_polling_before_shutdown_begins_is_not_mistaken_for_a_restart(monkeypatch):
    """Still up for 40 s after the command, then down for a minute."""
    world = World(monkeypatch, down=[(40, 100)])
    ok, _tracker = wait(world)
    assert ok
    assert world.now >= 100


def test_one_dropped_probe_is_not_a_restart(monkeypatch):
    world = World(monkeypatch, down=[(3, 3.5)])
    ok, tracker = wait(world)
    assert not ok and "did not restart" in tracker.details[0]


def test_a_device_that_stays_away_is_a_failure(monkeypatch):
    world = World(monkeypatch, down=[(5, 10_000)])
    ok, tracker = wait(world)
    assert not ok
    assert "Did not come back at h within 300s" in tracker.details[0]


def test_a_refused_login_after_the_restart_is_asked_once(monkeypatch):
    world = World(monkeypatch, login=LOGIN_REFUSED)
    ok, tracker = wait(world)
    assert not ok
    assert "refused" in tracker.details[0]
    assert world.logins == 1


def test_ssh_that_is_not_ready_yet_is_asked_again(monkeypatch):
    """The port opens before the login service is ready."""
    world = World(monkeypatch,
                  login=lambda now: LOGIN_OK if now >= 75 else LOGIN_UNREACHABLE)
    ok, _tracker = wait(world)
    assert ok
    assert world.logins > 1


def test_going_offline_can_be_optional(monkeypatch):
    world = World(monkeypatch, down=[])
    ok, tracker = wait(world, must_go_down=False, down_timeout=45)
    assert ok
    assert "did not go offline" in tracker.details[0]
    assert 45 <= world.now < 60


def test_without_an_account_an_open_port_is_enough(monkeypatch):
    world = World(monkeypatch, login=LOGIN_REFUSED)
    ok, _tracker = wait(world, login=False)
    assert ok
    assert world.logins == 0


# ── sending the command ───────────────────────────────────────────────── #


class Shell:
    reply: object = ""
    error: Exception | None = None
    sent: list = []

    def __init__(self, *a, **k):
        if type(self).error:
            raise type(self).error

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def send_command(self, cmd, timeout=None, label="", check=False):
        type(self).sent.append(cmd)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def shell(monkeypatch):
    Shell.reply, Shell.error, Shell.sent = "", None, []
    monkeypatch.setattr(provisioning, "CrestronSSH", Shell)
    return Shell


@pytest.mark.parametrize("reply", [
    "Rebooting system.  Please wait...",
    ConnectionLost("gone"),
    PromptTimeout("REBOOT", 15),
])
def test_a_restart_command_is_taken_when_the_device_starts_going_down(shell, reply):
    shell.reply = reply
    provisioning._send_restart_command("h", "admin", "pw", "REBOOT")
    assert shell.sent == ["REBOOT"]


def test_a_refused_restart_command_is_an_error(shell):
    shell.reply = "ERROR: Bad or Incomplete Command"
    with pytest.raises(CommandError):
        provisioning._send_restart_command("h", "admin", "pw", "REBOOT")


def test_failing_to_connect_is_an_error_not_a_reboot(shell):
    shell.error = OSError("no route to host")
    with pytest.raises(OSError):
        provisioning._send_restart_command("h", "admin", "pw", "REBOOT")


# ── provisioning ──────────────────────────────────────────────────────── #


@pytest.fixture
def provision(monkeypatch, shell):
    monkeypatch.setattr(provisioning, "_resolve_pubkey", lambda _p: None)
    shell.reply = " PUF: 2.8006.00284.01"
    shell.model = "MC4"

    def _run():
        return provisioning.provision_device(
            Device(ip="10.0.0.5"), "admin", "pw", Config(), None,
            headless=True, skip_firmware=True)

    return _run


def test_provisioning_reports_the_reboot_only_after_it_happened(monkeypatch, provision):
    world = World(monkeypatch, down=[(20, 80)])
    success, tracker, _ = provision()
    assert success
    assert tracker.statuses[4] == "ok"
    assert "REBOOT" in Shell.sent
    assert world.now >= 80


def test_provisioning_fails_when_the_reboot_could_not_be_sent(monkeypatch, provision):
    world = World(monkeypatch)

    def refuse(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(provisioning, "_send_restart_command", refuse)
    success, tracker, _ = provision()
    assert not success
    assert tracker.statuses[4] == "fail"
    assert "Reboot not sent" in tracker.details[4]
    assert world.now < 30, "waited for a reboot that was never sent"


def test_provisioning_fails_when_the_device_ignores_the_reboot(monkeypatch, provision):
    World(monkeypatch, down=[])
    success, tracker, _ = provision()
    assert not success and "did not restart" in tracker.details[4]


def test_provisioning_stops_at_a_refused_login_after_the_reboot(monkeypatch, provision):
    world = World(monkeypatch,
                  login=lambda now: LOGIN_OK if now < 5 else LOGIN_REFUSED)
    success, tracker, _ = provision()
    assert not success
    assert tracker.statuses[4] == "fail" and "refused" in tracker.details[4]
    assert world.logins == 2, "the refused login was retried"


# ── factory restore ───────────────────────────────────────────────────── #


@pytest.fixture
def restore(monkeypatch, shell):
    def _run(first_boot=True, down=((5, 60),)):
        world = World(monkeypatch, down=down)
        # Each restart begins when its command is sent.
        original = provisioning._send_restart_command

        def send(host, user, pw, command, **k):
            original(host, user, pw, command, **k)
            world.down = [(world.now + a, world.now + b) for a, b in down]

        monkeypatch.setattr(provisioning, "_send_restart_command", send)
        monkeypatch.setattr(CrestronFirstBoot, "check_first_boot",
                            staticmethod(lambda host, budget=10.0, web_ports=(): first_boot))
        tracker = _StepTracker("h", list(RESTORE_PHASE_NAMES))
        success, tracker = provisioning.restore_device(
            Device(ip="10.0.0.5"), "admin", "pw", None, headless=True, tracker=tracker)
        return success, tracker, world

    return _run


def test_a_restore_is_confirmed_by_the_first_boot_state(restore):
    success, tracker, world = restore(first_boot=True)
    assert success
    assert Shell.sent == ["INITIALIZE -y", "RESTORE -y"]
    assert tracker.details[3] == "Back online in first-boot state"
    # The second wait never logs in: the account no longer exists.
    assert world.logins == 1


def test_a_device_that_comes_back_configured_was_not_restored(restore):
    success, tracker, _ = restore(first_boot=False)
    assert not success
    assert tracker.statuses[3] == "fail"
    assert "not in first-boot state" in tracker.details[3]


def test_a_restore_that_never_restarts_the_device_fails(restore):
    success, tracker, _ = restore(down=())
    assert not success
    assert "did not restart" in tracker.details[3]


def test_a_refused_initialize_stops_before_anything_else(monkeypatch, shell):
    World(monkeypatch)
    shell.reply = "ERROR: Authentication level too low"
    success, tracker = provisioning.restore_device(
        Device(ip="10.0.0.5"), "admin", "pw", None, headless=True)
    assert not success
    assert tracker.statuses == ["fail", "pending", "pending", "pending"]
    assert Shell.sent == ["INITIALIZE -y"]
