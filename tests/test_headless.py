"""The command line and the non-interactive ``plan`` command.

Every device contact is stubbed; nothing here opens a connection.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import stat
from datetime import datetime

import pytest

from crestron_setup import cli, headless, provisioning
from crestron_setup import config as config_module
from crestron_setup.models import Config, Device, ExtraCommand, Profile, resolve_profile
from crestron_setup.provisioning import configuration_commands
from crestron_setup.ssh import LOGIN_OK, LOGIN_REFUSED, CrestronFirstBoot

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
NOON = datetime(2026, 3, 4, 12, 30, 45)


# ── one list of settings for the preview and the real run ─────────────── #


def test_the_settings_are_listed_in_the_order_they_are_sent():
    commands = [c for c, _ in configuration_commands(
        "admin", Config(), pubkey_name="id.pub", now=NOON)]
    assert commands == [
        "ADDPUBKEYTOUSER -N:admin -K:id.pub",
        "TIMEZONE 33",
        "TIMEDATE 12:30:45 03-04-2026",
        "SNTP SERVER:pool.ntp.org",
        "SNTP SYNC",
        "WEBPORT 8080",
        "SECUREWEBPORT 8443",
        "SETUSERLOGINATTEMPTS 5",
        "SETUSERLOCKOUTTIME 1m",
        "SETLOGINATTEMPTS 20",
        "SETLOCKOUTTIME 5m",
        "FIPSMODE OFF",
    ]


def test_no_key_means_no_key_command():
    commands = [c for c, _ in configuration_commands("admin", Config(), now=NOON)]
    assert not any(c.startswith("ADDPUBKEYTOUSER") for c in commands)


def test_a_profile_removes_what_it_skips_and_adds_its_own_last():
    from crestron_setup.models import SKIP

    config = Config()
    config.profiles["panel"] = Profile(
        fips_mode=SKIP, web_port=SKIP, pubkey_file=SKIP,
        extra_commands=[ExtraCommand(command="ECHO OFF", label="Quiet")])
    resolved = resolve_profile("panel", config)
    planned = configuration_commands("admin", resolved.config, resolved,
                                     pubkey_name="id.pub", now=NOON)
    commands = [c for c, _ in planned]
    assert not any(c.startswith(("FIPSMODE", "WEBPORT", "ADDPUBKEYTOUSER")) for c in commands)
    assert "SECUREWEBPORT 8443" in commands
    assert planned[-1] == ("ECHO OFF", "Quiet")


class Shell:
    """Stand-in for CrestronSSH that records what it is sent."""

    sent: list = []
    model = "MC4"

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def send_command(self, cmd, timeout=None, **_k):
        type(self).sent.append(cmd)
        return " PUF: 2.8006.00284.01"


@pytest.fixture
def stubbed(monkeypatch):
    """A device that accepts the login and every command, on a fake clock."""
    Shell.sent = []
    now = [0.0]
    monkeypatch.setattr(provisioning, "CrestronSSH", Shell)
    monkeypatch.setattr(provisioning, "_resolve_pubkey", lambda _p: None)
    monkeypatch.setattr(provisioning, "_login_state", lambda *a, **k: LOGIN_OK)
    monkeypatch.setattr(provisioning, "_clock", lambda: now[0])
    monkeypatch.setattr(provisioning.time, "sleep",
                        lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(provisioning, "_is_up", lambda _h: not 5 <= now[0] % 1000 < 60)
    return Shell


SENTINEL = [("TIMEZONE 99", "tz"), ("ECHO SENTINEL", "marker")]


def test_the_dry_run_previews_exactly_what_the_builder_returns(monkeypatch, stubbed):
    monkeypatch.setattr(provisioning, "configuration_commands", lambda *a, **k: SENTINEL)
    success, _, results = provisioning.provision_device(
        Device(ip="10.0.0.5"), "admin", "pw", Config(), None,
        headless=True, dry_run=True, skip_reboot=True)
    assert success
    assert results["planned_commands"].splitlines() == ["TIMEZONE 99", "ECHO SENTINEL"]
    assert "TIMEZONE 99" not in stubbed.sent, "a dry run sent a setting"


def test_the_real_run_sends_exactly_what_the_builder_returns(monkeypatch, stubbed):
    monkeypatch.setattr(provisioning, "configuration_commands", lambda *a, **k: SENTINEL)
    success, _, _ = provisioning.provision_device(
        Device(ip="10.0.0.5"), "admin", "pw", Config(), None,
        headless=True, skip_reboot=True, skip_firmware=True)
    assert success
    assert stubbed.sent[:2] == ["TIMEZONE 99", "ECHO SENTINEL"]


# ── the command line ──────────────────────────────────────────────────── #


def test_version_and_help_need_no_terminal(capsys):
    for flag in ("--version", "--help"):
        with pytest.raises(SystemExit) as caught:
            cli.main([flag])
        assert caught.value.code == 0
    out = capsys.readouterr().out
    assert "crestron-setup" in out and "plan" in out


def test_the_console_refuses_to_start_without_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_run_console",
                        lambda: pytest.fail("the console started without a terminal"))
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as caught:
        cli.main([])
    assert caught.value.code == 2
    assert "needs an interactive terminal" in capsys.readouterr().err


def test_the_console_starts_on_a_terminal(monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    started = []
    monkeypatch.setattr(cli, "_run_console", lambda: started.append(True))
    monkeypatch.setattr(cli.sys, "stdin", Tty())
    monkeypatch.setattr(cli.sys, "stdout", Tty())
    cli.main([])
    assert started == [True]


def test_an_unknown_command_is_a_usage_error():
    with pytest.raises(SystemExit) as caught:
        cli.main(["provision-everything"])
    assert caught.value.code == 2


def test_there_is_no_way_to_put_the_password_on_the_command_line():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["plan", "--batch", "b.csv", "--password", "pw"])


# ── the shared password ───────────────────────────────────────────────── #


def test_the_password_comes_from_the_named_environment_variable():
    env = {"SITE_PW": "S3cret!"}
    assert headless.read_shared_password(None, "SITE_PW", env) == "S3cret!"
    assert headless.read_shared_password(None, "OTHER", env) == ""


@posix_only
def test_a_private_password_file_is_read(tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("S3cret! with spaces\nignored second line\n")
    secret.chmod(0o600)
    assert headless.read_shared_password(str(secret), "X", {}) == "S3cret! with spaces"


@posix_only
@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_a_password_file_others_can_read_is_refused(tmp_path, mode):
    secret = tmp_path / "pw"
    secret.write_text("S3cret!\n")
    secret.chmod(mode)
    with pytest.raises(headless.PlanError) as caught:
        headless.read_shared_password(str(secret), "X", {})
    assert "chmod 600" in str(caught.value)
    assert "S3cret!" not in str(caught.value)


def test_a_missing_or_empty_password_file_is_refused(tmp_path):
    with pytest.raises(headless.PlanError):
        headless.read_shared_password(str(tmp_path / "nope"), "X", {})
    empty = tmp_path / "empty"
    empty.write_text("")
    empty.chmod(0o600)
    with pytest.raises(headless.PlanError, match="empty"):
        headless.read_shared_password(str(empty), "X", {})


# ── plan ──────────────────────────────────────────────────────────────── #


@pytest.fixture
def site(tmp_path, monkeypatch, stubbed):
    """A config folder, a batch file and stubbed devices."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_module, "_config_path",
                        lambda: tmp_path / "saved" / "config.yaml")
    monkeypatch.delenv(headless.PASSWORD_ENV, raising=False)
    contacted: list[str] = []

    def first_boot_batch(hosts, **_k):
        contacted.extend(hosts)
        return {host: host in site_state["first_boot"] for host in hosts}

    site_state = {"first_boot": set(), "contacted": contacted, "dir": tmp_path}
    monkeypatch.setattr(CrestronFirstBoot, "check_first_boot_batch",
                        staticmethod(first_boot_batch))
    (tmp_path / "batch.csv").write_text("host\n10.0.0.5\n10.0.0.6\n")
    return site_state


def run(argv, env_password=None, monkeypatch=None):
    if env_password is not None:
        monkeypatch.setenv(headless.PASSWORD_ENV, env_password)
    args = cli.build_parser().parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    status = headless.run_plan(args, stdout=out, stderr=err)
    return status, out.getvalue(), err.getvalue()


def test_a_plan_is_written_as_json_and_changes_nothing(site, monkeypatch, stubbed):
    status, out, err = run(["plan", "--batch", "batch.csv", "--username", "admin"],
                           env_password="S3cret!", monkeypatch=monkeypatch)
    assert status == headless.EXIT_OK
    report = json.loads(out)
    assert report["ok"] is True and report["dry_run"] is True
    assert [d["host"] for d in report["devices"]] == ["10.0.0.5", "10.0.0.6"]
    first = report["devices"][0]
    assert first["model"] == "MC4" and first["firmware_version"] == "2.8006.00284.01"
    assert "TIMEZONE 33" in first["planned_commands"]
    assert first["planned_commands"][-1] == "REBOOT"
    assert [s["status"] for s in first["steps"]].count("fail") == 0
    # Only reads were sent to the device.
    writes = [c for c in stubbed.sent if c.split()[0] in (
        "REBOOT", "ADDUSER", "PUF", "INITIALIZE", "RESTORE", "IPA", "DHCP")
        or (c.split()[0] in ("TIMEZONE", "WEBPORT", "FIPSMODE") and len(c.split()) > 1)]
    assert writes == []
    assert "S3cret!" not in out + err
    assert "No device was changed" in err


@posix_only
def test_the_plan_file_is_private(site, monkeypatch):
    status, out, _ = run(["plan", "--batch", "batch.csv", "--username", "admin",
                          "--out", "plans/plan.json"],
                         env_password="S3cret!", monkeypatch=monkeypatch)
    assert status == 0 and out == ""
    path = site["dir"] / "plans" / "plan.json"
    assert json.loads(path.read_text())["ok"] is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_one_unreadable_device_fails_the_run_but_keeps_the_others(site, monkeypatch):
    monkeypatch.setattr(
        provisioning, "_login_state",
        lambda host, *a, **k: LOGIN_REFUSED if host == "10.0.0.6" else LOGIN_OK)
    monkeypatch.setattr(provisioning, "_is_first_boot", lambda *a, **k: False)
    status, out, err = run(["plan", "--batch", "batch.csv", "--username", "admin"],
                           env_password="S3cret!", monkeypatch=monkeypatch)
    assert status == headless.EXIT_DEVICE_FAILED
    report = json.loads(out)
    assert report["ok"] is False
    good, bad = report["devices"]
    assert good["ok"] and good["planned_commands"]
    assert not bad["ok"] and "refused" in bad["error"]
    assert "FAIL  10.0.0.6" in err and "1 of 2 device(s) planned" in err


def test_a_device_that_raises_does_not_lose_the_others(site, monkeypatch):
    real = provisioning.provision_device

    def flaky(device, user, password, *a, **k):
        if device.ip == "10.0.0.5":
            raise RuntimeError(f"boom while using {password}")
        return real(device, user, password, *a, **k)

    monkeypatch.setattr(headless, "provision_device", flaky)
    status, out, _ = run(["plan", "--batch", "batch.csv", "--username", "admin"],
                         env_password="S3cret!", monkeypatch=monkeypatch)
    report = json.loads(out)
    assert status == headless.EXIT_DEVICE_FAILED
    assert report["devices"][0]["error"] == "RuntimeError: boom while using ****"
    assert report["devices"][1]["ok"] is True


def test_a_first_boot_device_is_reported_and_not_set_up(site, monkeypatch, stubbed):
    site["first_boot"].add("10.0.0.6")
    monkeypatch.setattr(CrestronFirstBoot, "try_create_account", staticmethod(
        lambda *a, **k: pytest.fail("a dry run created an account")))
    status, out, err = run(["plan", "--batch", "batch.csv", "--username", "admin"],
                           env_password="S3cret!", monkeypatch=monkeypatch)
    report = json.loads(out)
    assert status == 0
    assert report["devices"][1]["first_boot"] is True
    assert report["devices"][1]["planned_commands"] == []
    assert "first boot" in err


def test_rows_with_their_own_credentials_need_no_shared_ones(site, monkeypatch):
    (site["dir"] / "batch.csv").write_text(
        "host,username,password\n10.0.0.5,rowuser,RowPw!1\n")
    seen = []
    monkeypatch.setattr(provisioning, "_login_state",
                        lambda host, user, pw, **k: seen.append((user, pw)) or LOGIN_OK)
    status, out, err = run(["plan", "--batch", "batch.csv"])
    assert status == 0
    assert seen == [("rowuser", "RowPw!1")]
    assert "RowPw!1" not in out + err


@pytest.mark.parametrize("argv, config_text, said", [
    (["plan", "--batch", "missing.csv"], "", "batch file not found"),
    (["plan", "--batch", "batch.csv"], "", "no --username was given"),
    (["plan", "--batch", "batch.csv", "--username", "admin"],
     "ssh_key_auth: false\n", "no shared password was given"),
    (["plan", "--batch", "batch.csv", "--username", "admin", "--profile", "nope"],
     "", "nope"),
    (["plan", "--batch", "batch.csv", "--username", "admin"],
     "web_prot: 80\n", "unknown setting 'web_prot'"),
    (["plan", "--batch", "bad.csv", "--username", "admin"], "", "bad.csv"),
])
def test_nothing_is_contacted_when_the_run_cannot_start(site, monkeypatch, argv,
                                                        config_text, said):
    (site["dir"] / "config.yaml").write_text(config_text)
    (site["dir"] / "bad.csv").write_text("host,colour\n10.0.0.5,red\n")
    monkeypatch.setattr(provisioning, "_login_state",
                        lambda *a, **k: pytest.fail("a device was contacted"))
    status, out, err = run(argv)
    assert status == headless.EXIT_USAGE
    assert said in err and "Nothing was contacted" in err
    assert out == "" and site["contacted"] == []


def test_keys_alone_are_enough_when_key_auth_is_on(site, monkeypatch):
    seen = []
    monkeypatch.setattr(provisioning, "_login_state",
                        lambda host, user, pw, **k: seen.append((user, pw, k)) or LOGIN_OK)
    status, _, _ = run(["plan", "--batch", "batch.csv", "--username", "admin"])
    assert status == 0
    assert {(u, p) for u, p, _ in seen} == {("admin", "")}
    assert all(k.get("use_key_auth") for _, _, k in seen)


def test_a_password_in_a_profile_command_is_masked_in_the_plan(site, monkeypatch):
    (site["dir"] / "config.yaml").write_text(
        "profiles:\n  panel:\n    extra_commands:\n"
        "      - command: \"ADDUSER -N:svc -P:Sup3rSecret\"\n")
    (site["dir"] / "batch.csv").write_text("host,profile\n10.0.0.5,panel\n")
    status, out, _ = run(["plan", "--batch", "batch.csv", "--username", "admin"],
                         env_password="S3cret!", monkeypatch=monkeypatch)
    assert status == 0
    assert "ADDUSER -N:svc -P:****" in json.loads(out)["devices"][0]["planned_commands"]
    assert "Sup3rSecret" not in out


def test_the_plan_runs_through_main_with_an_exit_status(site, monkeypatch, capsys):
    monkeypatch.setenv(headless.PASSWORD_ENV, "S3cret!")
    with pytest.raises(SystemExit) as caught:
        cli.main(["plan", "--batch", "batch.csv", "--username", "admin"])
    assert caught.value.code == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_plan_arguments_are_what_the_help_says():
    args = cli.build_parser().parse_args(["plan", "--batch", "b.csv"])
    assert isinstance(args, argparse.Namespace)
    assert args.password_env == headless.PASSWORD_ENV
    assert args.out is None and args.firmware is False and args.profile is None
