"""Tests for certificate installation: the web server is only switched to a
new certificate after the device has confirmed it took it.  No device.
"""

from __future__ import annotations

import pytest

from crestron_setup import certificates, cli
from crestron_setup.certificates import (
    CertificatePlan,
    install_certificate,
    optional_path,
    plan_problems,
    reply_problem,
)
from crestron_setup.models import Config, Device
from crestron_setup.ssh import ConnectionLost, PromptTimeout

SECRET = "Pfx-S3cret!"


@pytest.fixture
def files(tmp_path):
    made = {}
    for name in ("site.pfx", "site.pem", "inter.cer", "root.crt"):
        path = tmp_path / name
        path.write_bytes(b"-----BEGIN CERTIFICATE-----\n")
        made[name] = path
    return made


def full_plan(files) -> CertificatePlan:
    return CertificatePlan(cert_file=files["site.pfx"], key_password=SECRET,
                           intermediate=files["inter.cer"], root=files["root.crt"])


# ── the plan ──────────────────────────────────────────────────────────── #


def test_the_switch_to_the_new_certificate_is_the_last_step(files):
    commands = [c for c, _ in full_plan(files).steps()]
    assert commands == [
        "CERTIFICATE ADDF root.crt ROOT",
        "CERTIFICATE ADDF inter.cer INTERMEDIATE",
        f"CERTIFICATE ADDF site.pfx WEBSERVER {SECRET}",
        f"SSL CA -P:{SECRET}",
    ]


def test_a_pem_certificate_takes_no_password(files):
    plan = CertificatePlan(cert_file=files["site.pem"], key_password="ignored")
    assert [c for c, _ in plan.steps()] == [
        "CERTIFICATE ADDF site.pem WEBSERVER", "SSL CA"]


def test_a_sound_plan_has_no_problems(files):
    assert plan_problems(full_plan(files)) == []


def test_blank_answers_mean_no_file():
    assert optional_path("") is None and optional_path("   ") is None
    assert optional_path(None) is None


@pytest.mark.parametrize("name, expected", [
    ("my cert.pem", "cannot be used in a device command"),
    ("cert;reboot.pem", "cannot be used in a device command"),
    ("cert.txt", "is not a .pem"),
])
def test_unusable_file_names_are_refused(tmp_path, name, expected):
    path = tmp_path / name
    path.write_bytes(b"x")
    assert any(expected in p for p in plan_problems(CertificatePlan(cert_file=path)))


def test_other_plan_problems_are_named(files, tmp_path):
    empty = tmp_path / "empty.pem"
    empty.write_bytes(b"")
    cases = [
        (CertificatePlan(cert_file=tmp_path / "missing.pem"), "not found"),
        (CertificatePlan(cert_file=empty), "is empty"),
        (CertificatePlan(cert_file=files["site.pem"], root=files["site.pem"]),
         "same name"),
        (CertificatePlan(cert_file=files["site.pem"], intermediate=files["site.pfx"]),
         "not a key bundle"),
        (CertificatePlan(cert_file=files["site.pfx"], key_password="two words"),
         "cannot be passed to the device"),
    ]
    for plan, expected in cases:
        assert any(expected in p for p in plan_problems(plan)), expected


@pytest.mark.parametrize("reply", [
    "ERROR: Bad or Incomplete Command",
    "Failed to add certificate",
    "Invalid password",
    "Unable to open file site.pfx",
    "Certificate file not found",
])
def test_replies_that_are_not_success(reply):
    assert reply_problem(reply)


@pytest.mark.parametrize("reply", ["", "Certificate added to WEBSERVER store.",
                                   "SSL configured for CA-signed certificate"])
def test_replies_that_are_success(reply):
    assert reply_problem(reply) is None


# ── installing ────────────────────────────────────────────────────────── #


class Shell:
    replies: dict = {}
    sent: list = []
    connected = 0
    bye: list = []

    def __init__(self, *a, **k):
        pass

    def connect(self):
        type(self).connected += 1

    def send_command(self, cmd, timeout=None, label="", check=False):
        type(self).sent.append(cmd)
        reply = next((r for prefix, r in self.replies.items()
                      if cmd.upper().startswith(prefix)), "")
        if isinstance(reply, Exception):
            raise reply
        return reply

    def disconnect(self, send_bye=True):
        type(self).bye.append(send_bye)


@pytest.fixture
def device(monkeypatch):
    """A fake processor: records uploads, removals and console commands."""
    Shell.replies, Shell.sent, Shell.connected, Shell.bye = {}, [], 0, []
    state = {"uploaded": [], "removed": [], "fail_upload": None, "fail_remove": False}

    def upload(host, user, pw, local, remote_dir, **k):
        name = local.rsplit("/", 1)[-1]
        if name == state["fail_upload"]:
            return False
        state["uploaded"].append(name)
        return True

    def remove(host, user, pw, remote_path, **k):
        if state["fail_remove"]:
            return False
        state["removed"].append(remote_path)
        return True

    monkeypatch.setattr(certificates, "sftp_upload", upload)
    monkeypatch.setattr(certificates, "sftp_remove", remove)
    monkeypatch.setattr(certificates, "CrestronSSH", Shell)
    return state


def install(plan):
    return install_certificate("10.0.0.5", "admin", "pw", plan)


def test_a_full_install(device, files):
    Shell.replies = {"SSL": "SSL: CA-signed"}
    result = install(full_plan(files))
    assert result.success and result.ssl_changed
    assert device["uploaded"] == ["root.crt", "inter.cer", "site.pfx"]
    assert Shell.sent[-2].startswith("SSL CA")
    assert Shell.sent[-1] == "SSL"
    assert Shell.bye == [True]


def test_the_uploaded_files_are_taken_off_the_device_again(device, files):
    install(full_plan(files))
    assert sorted(device["removed"]) == ["/user/inter.cer", "/user/root.crt",
                                        "/user/site.pfx"]


def test_ssl_is_not_switched_when_the_certificate_was_rejected(device, files):
    Shell.replies = {"CERTIFICATE ADDF SITE.PFX": "ERROR: Invalid password"}
    result = install(full_plan(files))
    assert not result.success
    assert not result.ssl_changed
    assert not any(c.startswith("SSL") for c in Shell.sent)
    assert "SSL mode left unchanged" in result.detail


def test_a_failure_without_the_word_error_still_stops_the_install(device, files):
    Shell.replies = {"CERTIFICATE ADDF ROOT.CRT": "Failed to add certificate"}
    result = install(full_plan(files))
    assert not result.success
    assert Shell.sent == ["CERTIFICATE ADDF root.crt ROOT"]


@pytest.mark.parametrize("failing", ["root.crt", "inter.cer", "site.pfx"])
def test_any_failed_upload_stops_before_the_console(device, files, failing):
    device["fail_upload"] = failing
    result = install(full_plan(files))
    assert not result.success and failing in result.detail
    assert Shell.connected == 0


def test_no_reply_while_adding_leaves_ssl_alone(device, files):
    Shell.replies = {"CERTIFICATE ADDF SITE.PFX": PromptTimeout("CERTIFICATE ADDF", 30)}
    result = install(full_plan(files))
    assert not result.success and not result.ssl_changed
    assert Shell.bye == [False], "typed into a session that was not at a prompt"


def test_a_password_prompt_from_ssl_ca_is_reported_and_not_answered(device, files):
    Shell.replies = {"SSL CA": PromptTimeout("SSL CA", 60)}
    result = install(CertificatePlan(cert_file=files["site.pfx"]))
    assert not result.success and result.ssl_changed
    assert "private key password" in result.detail
    assert Shell.bye == [False]


def test_a_dropped_session_while_activating_is_flagged(device, files):
    Shell.replies = {"SSL CA": ConnectionLost("closed")}
    result = install(full_plan(files))
    assert not result.success and result.ssl_changed


def test_a_rejected_ssl_ca_is_a_failure(device, files):
    Shell.replies = {"SSL CA": "ERROR: No CA certificate installed"}
    result = install(full_plan(files))
    assert not result.success and "not accepted" in result.detail


def test_the_key_password_never_appears_in_a_result(device, files):
    for replies in (
        {"CERTIFICATE ADDF SITE.PFX": "ERROR: nope"},
        {"CERTIFICATE ADDF SITE.PFX": PromptTimeout("x", 1)},
        {"CERTIFICATE ADDF SITE.PFX": ConnectionLost("x")},
        {"SSL CA": "ERROR: nope"},
        {"SSL CA": ValueError(f"bad command SSL CA -P:{SECRET}")},
    ):
        Shell.replies, Shell.sent = replies, []
        result = install(full_plan(files))
        assert SECRET not in result.detail
        assert all(SECRET not in note for note in result.notes)


def test_a_key_bundle_left_on_the_device_is_called_out(device, files):
    device["fail_remove"] = True
    result = install(full_plan(files))
    assert result.success
    assert any("site.pfx" in n and "private key" in n for n in result.notes)


def test_files_are_removed_even_when_the_install_fails(device, files):
    Shell.replies = {"CERTIFICATE ADDF ROOT.CRT": "ERROR: nope"}
    install(full_plan(files))
    assert "/user/site.pfx" in device["removed"]


# ── the bulk flow ─────────────────────────────────────────────────────── #


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


@pytest.fixture
def bulk(monkeypatch):
    installed: list[str] = []

    def fake_install(host, user, pw, plan, use_key_auth=False, on_step=None):
        installed.append(host)
        return certificates.CertificateResult(True, "Installed and activated", True)

    monkeypatch.setattr(cli, "install_certificate", fake_install)
    monkeypatch.setattr(cli, "_header", lambda *a, **k: None)

    def _run(devices, answers):
        queue = list(answers)

        def take(*a, **k):
            assert queue, f"asked for more input than scripted: {a[:1]}"
            return _Answer(queue.pop(0))

        for name in ("path", "password", "confirm", "text", "select"):
            monkeypatch.setattr(cli.questionary, name, take)
        cli._flow_bulk_deploy_cert(devices, "admin", "pw", Config())
        assert not queue, f"unused answers: {queue}"
        return installed

    return _run


def test_first_boot_devices_are_skipped_not_contacted(bulk, files):
    devices = [Device(ip="10.0.0.1"), Device(ip="10.0.0.2", is_first_boot=True)]
    installed = bulk(devices, [str(files["site.pem"]), "", "", True])
    assert installed == ["10.0.0.1"]


def test_nothing_is_asked_when_every_device_is_first_boot(bulk):
    assert bulk([Device(ip="10.0.0.2", is_first_boot=True)], []) == []


def test_an_unusable_file_contacts_no_device(bulk, tmp_path):
    bad = tmp_path / "my cert.pem"
    bad.write_bytes(b"x")
    assert bulk([Device(ip="10.0.0.1")], [str(bad), "", ""]) == []


def test_declining_the_confirmation_contacts_no_device(bulk, files):
    assert bulk([Device(ip="10.0.0.1")], [str(files["site.pem"]), "", "", False]) == []
