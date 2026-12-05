"""Tests for the process-wide state that parallel runs share."""

from __future__ import annotations

import logging
import os
import sys
import threading

import pytest

from crestron_setup import cli, ctp, provisioning, ssh
from crestron_setup.provisioning import _quiet_ssh, _StepTracker


# ── _quiet_ssh ────────────────────────────────────────────────────────── #


def test_overlapping_quiet_sections_put_stderr_back():
    """Two threads whose sections overlap: A enters, B enters, A leaves, B leaves."""
    real_stderr = sys.stderr
    logger = logging.getLogger("paramiko")
    real_level = logger.level
    a_inside, b_inside, a_done = (threading.Event() for _ in range(3))

    def first():
        with _quiet_ssh():
            a_inside.set()
            b_inside.wait(5)
        a_done.set()

    def second():
        a_inside.wait(5)
        with _quiet_ssh():
            b_inside.set()
            a_done.wait(5)
            # The first section has ended; this one must still be quiet.
            assert sys.stderr is not real_stderr
            assert logger.level == logging.CRITICAL

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert sys.stderr is real_stderr
    assert logger.level == real_level


def test_many_threads_leave_stderr_as_they_found_it():
    real_stderr = sys.stderr

    def work():
        for _ in range(200):
            with _quiet_ssh():
                pass

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sys.stderr is real_stderr


def test_quiet_sections_nest():
    real_stderr = sys.stderr
    with _quiet_ssh():
        with _quiet_ssh():
            assert sys.stderr is not real_stderr
        assert sys.stderr is not real_stderr
    assert sys.stderr is real_stderr


def test_stderr_is_restored_when_the_body_raises():
    real_stderr = sys.stderr
    with pytest.raises(RuntimeError):
        with _quiet_ssh():
            raise RuntimeError("boom")
    assert sys.stderr is real_stderr


# ── the SSH agent socket ──────────────────────────────────────────────── #


@pytest.fixture
def fresh_agent(monkeypatch):
    monkeypatch.setattr(ssh, "_agent_configured", False)
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)


def test_the_configured_agent_is_set_once_and_left(monkeypatch, fresh_agent):
    looked = []
    monkeypatch.setattr(ssh, "_detect_agent_socket",
                        lambda: looked.append(1) or "/tmp/agent.sock")
    for _ in range(3):
        ssh._use_configured_agent()
    assert os.environ["SSH_AUTH_SOCK"] == "/tmp/agent.sock"
    assert len(looked) == 1


def test_no_configured_agent_leaves_the_environment_alone(monkeypatch, fresh_agent):
    monkeypatch.setattr(ssh, "_detect_agent_socket", lambda: None)
    ssh._use_configured_agent()
    assert "SSH_AUTH_SOCK" not in os.environ


def test_connecting_does_not_unset_the_agent_for_other_threads(monkeypatch, fresh_agent):
    """A connection used to restore the variable to '' when it finished."""
    monkeypatch.setattr(ssh, "_detect_agent_socket", lambda: "/tmp/agent.sock")

    class Client:
        def connect(self, host, **kwargs):
            assert os.environ["SSH_AUTH_SOCK"] == "/tmp/agent.sock"

    ssh._connect_client(Client(), "h", "admin", "", use_key_auth=True)
    assert os.environ["SSH_AUTH_SOCK"] == "/tmp/agent.sock"


# ── the project deploy worker ─────────────────────────────────────────── #


class FakeCTP:
    fail_at = ""
    closed = 0

    def __init__(self, host, username, password):
        pass

    def connect(self):
        if self.fail_at == "connect":
            raise OSError("connection refused")

    def upload_project(self, path, progress_callback=None):
        if progress_callback:
            progress_callback(50, 100)
        if self.fail_at == "upload":
            raise RuntimeError("Device did not enter XMODEM receive mode")
        return True

    def disconnect(self):
        type(self).closed += 1


@pytest.fixture
def deploy(monkeypatch, tmp_path):
    FakeCTP.fail_at, FakeCTP.closed = "", 0
    monkeypatch.setattr(ctp, "CrestronCTP", FakeCTP)
    project = tmp_path / "room.ch5z"
    project.write_bytes(b"x" * 100)

    def _run():
        tracker = _StepTracker("h", ["Upload", "Deploy"])
        ok = cli._deploy_project_worker("h", "admin", "pw", str(project), tracker)
        return ok, tracker

    return _run


def test_a_project_deploy_reports_both_steps(deploy):
    ok, tracker = deploy()
    assert ok
    assert tracker.statuses == ["ok", "ok"]
    assert FakeCTP.closed == 1


@pytest.mark.parametrize("fail_at, expected", [
    ("connect", "connection refused"),
    ("upload", "XMODEM"),
])
def test_a_failed_project_deploy_is_recorded_not_raised(deploy, fail_at, expected):
    FakeCTP.fail_at = fail_at
    ok, tracker = deploy()
    assert not ok
    assert tracker.statuses == ["fail", "pending"]
    assert expected in tracker.details[0]


def test_the_session_is_closed_after_a_failed_upload(deploy):
    FakeCTP.fail_at = "upload"
    deploy()
    assert FakeCTP.closed == 1


def test_no_quiet_section_is_left_open_after_use():
    with _quiet_ssh():
        assert provisioning._quiet_depth == 1
    assert provisioning._quiet_depth == 0
