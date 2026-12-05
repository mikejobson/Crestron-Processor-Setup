"""Who the tool trusts: SSH host keys, its own update, the public key it
hands out, and who can read the file its settings are saved in.

No test here opens a connection.
"""

from __future__ import annotations

import hashlib
import io
import os
import stat
import sys

import paramiko
import pytest
import yaml
from rich.console import Console

from crestron_setup import config as config_module
from crestron_setup import hostkeys, provisioning, ssh, updater
from crestron_setup.config import ConfigError, load_config, save_config
from crestron_setup.models import (
    HOST_KEYS_FIRST_BOOT,
    HOST_KEYS_OFF,
    HOST_KEYS_STRICT,
    Config,
    Device,
    FirmwareSource,
    setting_warnings,
)
from crestron_setup.provisioning import (
    PublicKeyError,
    _establish_account,
    _login_failure,
    _resolve_pubkey,
    _StepTracker,
    pubkey_problem,
    pubkey_summary,
)
from crestron_setup.ssh import (
    LOGIN_KEY_CHANGED,
    LOGIN_OK,
    CrestronFirstBoot,
    HostKeyChanged,
    probe_login,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")


@pytest.fixture(scope="module")
def keys():
    return paramiko.ECDSAKey.generate(), paramiko.ECDSAKey.generate()


# ── the host-key store ────────────────────────────────────────────────── #


def test_a_new_device_is_remembered(keys):
    first, _ = keys
    assert hostkeys.remember("10.0.0.5", first) is False
    assert hostkeys.known() == [
        ("10.0.0.5", first.get_name(), hostkeys.fingerprint(first))]
    assert hostkeys.fingerprint(first).startswith("SHA256:")


@posix_only
def test_the_key_file_is_private(keys):
    hostkeys.remember("10.0.0.5", keys[0])
    path = hostkeys.known_hosts_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["known_hosts"]


def test_the_same_key_again_changes_nothing(keys):
    hostkeys.remember("10.0.0.5", keys[0])
    before = hostkeys.known_hosts_path().read_text()
    assert hostkeys.remember("10.0.0.5", keys[0]) is False
    assert hostkeys.known_hosts_path().read_text() == before


def test_a_different_key_is_not_written_over_the_first(keys):
    first, second = keys
    hostkeys.remember("10.0.0.5", first)
    with pytest.raises(paramiko.BadHostKeyException):
        hostkeys.remember("10.0.0.5", second)
    assert hostkeys.known()[0][2] == hostkeys.fingerprint(first)


def test_replacing_leaves_only_the_new_key_and_other_devices_alone(keys):
    first, second = keys
    hostkeys.remember("10.0.0.5", first)
    hostkeys.remember("10.0.0.6", first)
    assert hostkeys.remember("10.0.0.5", second, replace=True) is True
    assert dict((h, f) for h, _, f in hostkeys.known()) == {
        "10.0.0.5": hostkeys.fingerprint(second),
        "10.0.0.6": hostkeys.fingerprint(first),
    }


def test_forgetting_one_device_and_all_of_them(keys):
    hostkeys.remember("10.0.0.5", keys[0])
    hostkeys.remember("10.0.0.6", keys[1])
    assert hostkeys.forget("10.0.0.5") is True
    assert hostkeys.forget("10.0.0.5") is False
    assert [row[0] for row in hostkeys.known()] == ["10.0.0.6"]
    assert hostkeys.forget_all() == 1
    assert hostkeys.known() == []
    assert hostkeys.forget("never-seen") is False


@posix_only
def test_a_folder_that_cannot_be_written_is_reported_not_fatal(tmp_path, monkeypatch, keys):
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    monkeypatch.setattr(hostkeys, "known_hosts_path", lambda: locked / "known_hosts")
    try:
        assert hostkeys.remember("10.0.0.5", keys[0]) is False
    finally:
        locked.chmod(0o700)
    assert "cannot be saved" in hostkeys.store_problem()


def test_a_store_that_cannot_be_read_is_reported_not_fatal(tmp_path, monkeypatch, keys):
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(hostkeys, "known_hosts_path", lambda: blocker / "known_hosts")
    ssh.new_client()
    assert "cannot be read" in hostkeys.store_problem()
    assert hostkeys.remember("10.0.0.5", keys[0]) is False
    assert hostkeys.known() == [] and hostkeys.forget("10.0.0.5") is False


@pytest.mark.parametrize("mode, first_boot, probe, expected", [
    (HOST_KEYS_STRICT, False, False, hostkeys.TRUST_KNOWN),
    (HOST_KEYS_STRICT, True, False, hostkeys.TRUST_KNOWN),
    (HOST_KEYS_FIRST_BOOT, False, False, hostkeys.TRUST_KNOWN),
    (HOST_KEYS_FIRST_BOOT, True, False, hostkeys.TRUST_REPLACE),
    (HOST_KEYS_OFF, False, False, hostkeys.TRUST_ANY),
    (HOST_KEYS_STRICT, False, True, hostkeys.TRUST_ANY),
])
def test_how_far_each_kind_of_connection_is_trusted(mode, first_boot, probe, expected):
    hostkeys.configure(mode)
    assert hostkeys.trust_for(first_boot=first_boot, probe=probe) == expected


def test_an_unknown_mode_is_treated_as_strict():
    hostkeys.configure("whatever")
    assert hostkeys.mode() == HOST_KEYS_STRICT


def test_a_normal_client_is_given_the_recorded_keys(keys):
    """With them loaded paramiko itself refuses a different key."""
    hostkeys.remember("10.0.0.5", keys[0])
    client = ssh.new_client()
    assert client.get_host_keys().lookup("10.0.0.5")[keys[0].get_name()] == keys[0]
    assert not isinstance(client._policy, paramiko.AutoAddPolicy)


def test_a_normal_client_records_a_device_it_has_not_met(keys):
    client = ssh.new_client()
    client._policy.missing_host_key(client, "10.0.0.9", keys[0])
    assert [row[0] for row in hostkeys.known()] == ["10.0.0.9"]


def test_two_first_meetings_at_once_cannot_disagree(keys):
    """Both clients were built before either saw the device."""
    first, second = keys
    one, two = ssh.new_client(), ssh.new_client()
    one._policy.missing_host_key(one, "10.0.0.9", first)
    with pytest.raises(paramiko.BadHostKeyException):
        two._policy.missing_host_key(two, "10.0.0.9", second)


def test_the_first_boot_look_records_nothing(keys):
    client = ssh.new_client(probe=True)
    client._policy.missing_host_key(client, "10.0.0.9", keys[0])
    assert hostkeys.known() == []


def test_first_boot_mode_replaces_the_key_when_creating_the_account(keys):
    first, second = keys
    hostkeys.remember("10.0.0.5", first)
    hostkeys.configure(HOST_KEYS_FIRST_BOOT)
    client = ssh.new_client(first_boot=True)
    assert client.get_host_keys().lookup("10.0.0.5") is None
    client._policy.missing_host_key(client, "10.0.0.5", second)
    assert client._policy.replaced is True
    assert hostkeys.known()[0][2] == hostkeys.fingerprint(second)
    # An ordinary login in the same mode still checks.
    assert ssh.new_client().get_host_keys().lookup("10.0.0.5") is not None


# ── a changed key stops a login ───────────────────────────────────────── #


class ChangedKeyClient:
    """Stand-in for paramiko.SSHClient at an address whose key changed."""

    def __init__(self, keys):
        self.keys = keys
        self.connects = 0
        self.shells = 0
        self.closed = False

    def set_missing_host_key_policy(self, _policy):
        pass

    def get_host_keys(self):
        return paramiko.HostKeys()

    def connect(self, host, **_kwargs):
        self.connects += 1
        raise paramiko.BadHostKeyException(host, self.keys[1], self.keys[0])

    def invoke_shell(self, **_kwargs):
        self.shells += 1
        raise AssertionError("a shell was opened on an unverified device")

    def close(self):
        self.closed = True


@pytest.fixture
def changed(monkeypatch, keys):
    client = ChangedKeyClient(keys)
    monkeypatch.setattr(ssh.paramiko, "SSHClient", lambda: client)
    return client


def test_a_changed_key_is_its_own_answer_and_is_asked_once(changed):
    assert probe_login("10.0.0.5", "admin", "S3cret!") == LOGIN_KEY_CHANGED
    assert changed.connects == 1 and changed.closed


def test_a_changed_key_does_not_fall_back_from_keys_to_the_password(changed, monkeypatch):
    monkeypatch.setattr(ssh, "_use_configured_agent", lambda: None)
    with pytest.raises(HostKeyChanged):
        ssh._connect_client(changed, "10.0.0.5", "admin", "S3cret!", use_key_auth=True)
    assert changed.connects == 1


def test_the_error_names_both_fingerprints_and_no_password(changed, keys):
    with pytest.raises(HostKeyChanged) as caught:
        ssh._connect_client(changed, "10.0.0.5", "admin", "S3cret!")
    text = str(caught.value)
    assert hostkeys.fingerprint(keys[0]) in text and hostkeys.fingerprint(keys[1]) in text
    assert "Forget" in text or "forget" in text
    assert "S3cret!" not in text


def test_a_session_is_not_opened_on_a_changed_key(changed):
    with pytest.raises(HostKeyChanged):
        ssh.CrestronSSH("10.0.0.5", "admin", "S3cret!").connect()
    assert changed.shells == 0


def test_the_new_password_is_not_typed_into_a_changed_key(changed):
    with pytest.raises(HostKeyChanged):
        CrestronFirstBoot.try_create_account("10.0.0.5", "admin", "S3cret!")
    assert changed.shells == 0 and changed.closed


def test_uploads_fail_on_a_changed_key(changed, tmp_path):
    payload = tmp_path / "file.bin"
    payload.write_bytes(b"x")
    assert ssh.sftp_upload("10.0.0.5", "admin", "pw", str(payload), "/user") is False
    assert changed.connects == 1


# ── provisioning ──────────────────────────────────────────────────────── #


@pytest.fixture
def phase1(monkeypatch):
    calls = {"login": 0, "first_boot": 0, "create": 0}

    def _run(logins, first_boot=False, created=False, device=None):
        states = list(logins)

        def login(*a, **k):
            calls["login"] += 1
            return states.pop(0)

        def check(host, budget=1.0, web_ports=()):
            calls["first_boot"] += 1
            return first_boot

        def create(host, user, pw):
            calls["create"] += 1
            if isinstance(created, Exception):
                raise created
            return created

        monkeypatch.setattr(provisioning, "_login_state", login)
        monkeypatch.setattr(CrestronFirstBoot, "check_first_boot", staticmethod(check))
        monkeypatch.setattr(CrestronFirstBoot, "try_create_account", staticmethod(create))
        return _establish_account("h", device or Device(ip="h"), "admin", "pw",
                                  Config()), calls

    return _run


def test_a_changed_key_fails_phase_one_without_asking_about_first_boot(phase1):
    result, calls = phase1([LOGIN_KEY_CHANGED], first_boot=True, created=True)
    assert not result.ok
    assert "forget the old key" in result.detail
    assert calls == {"login": 1, "first_boot": 0, "create": 0}


def test_first_boot_mode_lets_a_factory_device_take_over_an_address(phase1):
    hostkeys.configure(HOST_KEYS_FIRST_BOOT)
    result, calls = phase1([LOGIN_KEY_CHANGED], first_boot=True, created=True)
    assert result.ok
    assert calls == {"login": 1, "first_boot": 1, "create": 1}


def test_first_boot_mode_still_refuses_a_changed_key_on_a_set_up_device(phase1):
    hostkeys.configure(HOST_KEYS_FIRST_BOOT)
    result, calls = phase1([LOGIN_KEY_CHANGED], first_boot=False)
    assert not result.ok and "forget the old key" in result.detail
    assert calls["create"] == 0


def test_a_known_first_boot_device_with_a_changed_key_is_reported(phase1):
    result, calls = phase1([], created=HostKeyChanged("h"),
                           device=Device(ip="h", is_first_boot=True))
    assert not result.ok and "forget the old key" in result.detail
    assert calls == {"login": 0, "first_boot": 0, "create": 1}


def test_the_failure_text_says_what_to_do():
    text = _login_failure(LOGIN_KEY_CHANGED, "admin")
    assert text[0].isupper()
    assert "nothing was sent" in text and "Settings → SSH Host Keys" in text


def test_waiting_for_a_login_stops_at_a_changed_key(monkeypatch):
    asked = []
    monkeypatch.setattr(provisioning, "_login_state",
                        lambda *a, **k: asked.append(1) or LOGIN_KEY_CHANGED)
    monkeypatch.setattr(provisioning.time, "sleep",
                        lambda _s: pytest.fail("polled a changed key"))
    assert provisioning._await_login("h", "admin", "pw", timeout=60) == LOGIN_KEY_CHANGED
    assert len(asked) == 1


class _Live:
    def update(self, _t):
        pass


def test_a_restart_that_comes_back_with_another_key_is_a_failure(monkeypatch):
    now = [0.0]
    logins = []
    monkeypatch.setattr(provisioning, "_clock", lambda: now[0])
    monkeypatch.setattr(provisioning.time, "sleep",
                        lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(provisioning, "_is_up", lambda _h: not 5 <= now[0] < 60)
    monkeypatch.setattr(provisioning, "_login_state",
                        lambda *a, **k: logins.append(1) or LOGIN_KEY_CHANGED)
    tracker = _StepTracker("h", ["Reboot"])
    assert not provisioning._await_restart("h", "admin", "pw", tracker, 0, _Live())
    assert tracker.details[0].startswith("Back online, but the SSH host key")
    assert len(logins) == 1


def test_a_restore_forgets_the_devices_old_key(monkeypatch, keys):
    """The device was wiped on the operator's order; it is met afresh."""
    hostkeys.remember("10.0.0.5", keys[0])
    hostkeys.remember("10.0.0.6", keys[1])
    monkeypatch.setattr(provisioning, "_send_restart_command", lambda *a, **k: None)

    def restarted(host, user, pw, tracker, phase, live, **_k):
        tracker.ok(phase, "back")
        return True

    monkeypatch.setattr(provisioning, "_await_restart", restarted)
    monkeypatch.setattr(provisioning.time, "sleep", lambda _s: None)
    monkeypatch.setattr(CrestronFirstBoot, "check_first_boot",
                        staticmethod(lambda host, budget=10.0, web_ports=(): True))
    success, _ = provisioning.restore_device(
        Device(ip="10.0.0.5"), "admin", "pw", None, headless=True)
    assert success
    assert [row[0] for row in hostkeys.known()] == ["10.0.0.6"]


# ── the setting ───────────────────────────────────────────────────────── #


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_module, "_config_path",
                        lambda: tmp_path / "saved" / "config.yaml")
    return tmp_path


def test_checking_is_strict_unless_the_config_says_otherwise(isolated_config):
    assert load_config().host_key_checking == HOST_KEYS_STRICT


@pytest.mark.parametrize("written, loaded", [
    ("off", HOST_KEYS_OFF), ("OFF", HOST_KEYS_OFF),
    ("first-boot", HOST_KEYS_FIRST_BOOT), ("strict", HOST_KEYS_STRICT),
])
def test_the_mode_is_read_as_written(isolated_config, written, loaded):
    # "off" is a YAML 1.1 boolean; it must arrive as the word.
    (isolated_config / "config.yaml").write_text(f"host_key_checking: {written}\n")
    assert load_config().host_key_checking == loaded


@pytest.mark.parametrize("written", ["no", "false", "sometimes", "1"])
def test_an_unknown_mode_stops_the_tool(isolated_config, written):
    (isolated_config / "config.yaml").write_text(f"host_key_checking: {written}\n")
    with pytest.raises(ConfigError) as caught:
        load_config()
    assert any("host_key_checking" in p for p in caught.value.problems)


def test_the_mode_survives_a_save(isolated_config):
    path = save_config(Config(host_key_checking=HOST_KEYS_FIRST_BOOT))
    assert yaml.safe_load(path.read_text())["host_key_checking"] == "first-boot"
    (isolated_config / "config.yaml").write_text(path.read_text())
    assert load_config().host_key_checking == HOST_KEYS_FIRST_BOOT


def test_weaker_modes_are_flagged():
    assert not [w for w in setting_warnings(Config()) if "host_key_checking" in w]
    for weaker in (HOST_KEYS_OFF, HOST_KEYS_FIRST_BOOT):
        warnings = setting_warnings(Config(host_key_checking=weaker))
        assert any("host_key_checking" in w for w in warnings)


# ── the saved config ──────────────────────────────────────────────────── #


@posix_only
def test_the_saved_config_is_readable_only_by_its_owner(isolated_config):
    config = Config()
    config.firmware_urls["MC4"] = FirmwareSource(
        url="https://example.invalid/mc4.puf", headers={"Authorization": "Bearer t"})
    path = save_config(config)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@posix_only
def test_saving_again_tightens_a_file_that_was_readable_by_others(isolated_config):
    path = save_config(Config())
    path.chmod(0o644)
    save_config(Config())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_failed_save_leaves_the_old_file_and_no_scraps(isolated_config, monkeypatch):
    path = save_config(Config(ntp_server="first.example"))
    before = path.read_text()

    def broken(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(config_module.os, "replace", broken)
    with pytest.raises(OSError):
        save_config(Config(ntp_server="second.example"))
    assert path.read_text() == before
    assert [p.name for p in path.parent.iterdir()] == ["config.yaml"]


@posix_only
def test_files_written_under_sudo_are_handed_back_to_the_homes_owner(
        tmp_path, monkeypatch, keys):
    """sudo on macOS keeps HOME: root must not leave root-only files there."""
    home = tmp_path / "home"
    home.mkdir()
    owner = home.stat()
    chowned: list[tuple[str, int, int]] = []
    monkeypatch.setattr(config_module.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(config_module.os, "geteuid", lambda: owner.st_uid + 1)
    monkeypatch.setattr(config_module.os, "chown",
                        lambda p, uid, gid: chowned.append((str(p), uid, gid)))
    monkeypatch.setattr(config_module, "_config_path",
                        lambda: home / ".config" / "crestron-setup" / "config.yaml")
    monkeypatch.setattr(hostkeys, "known_hosts_path",
                        lambda: home / ".config" / "crestron-setup" / "known_hosts")

    save_config(Config())
    hostkeys.remember("10.0.0.5", keys[0])

    assert all((uid, gid) == (owner.st_uid, owner.st_gid) for _, uid, gid in chowned)
    names = [p.rsplit("/", 1)[-1] for p, _, _ in chowned]
    assert "crestron-setup" in names and ".config" in names   # the folders it made
    assert sum(n.startswith(".config-") for n in names) == 1   # the config file
    assert sum(n.startswith(".known_hosts-") for n in names) == 1

    # Outside the home directory nothing is touched.
    chowned.clear()
    config_module.hand_back(tmp_path / "elsewhere.json")
    assert chowned == []


@posix_only
def test_nothing_is_handed_back_when_the_home_is_your_own(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_module.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(config_module.os, "chown",
                        lambda *a: pytest.fail("changed an owner without need"))
    monkeypatch.setattr(config_module, "_config_path",
                        lambda: home / ".config" / "crestron-setup" / "config.yaml")
    save_config(Config())


# ── the public key ────────────────────────────────────────────────────── #

PUBLIC = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEBBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB tech@bench"
PRIVATE = ("-----BEGIN OPENSSH PRIVATE KEY-----\n"
           "b3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----\n")


@pytest.mark.parametrize("text, expected", [
    (PUBLIC + "\n", None),
    ("# comment\n" + PUBLIC + "\n" + PUBLIC.replace("tech", "other") + "\n", None),
    ("---- BEGIN SSH2 PUBLIC KEY ----\nAAAA\n---- END SSH2 PUBLIC KEY ----\n", None),
    (PRIVATE, "private key"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n", "private key"),
    ("", "empty"),
    ("   \n", "empty"),
    ("<html><body>404 Not Found</body></html>", "does not contain"),
    ("ssh-ed25519 not*base64 tech@bench", "does not contain"),
])
def test_what_may_be_uploaded_as_a_public_key(text, expected):
    problem = pubkey_problem(text)
    assert (problem is None) if expected is None else (expected in problem)


def test_a_private_key_file_is_refused(tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text(PRIVATE)
    with pytest.raises(PublicKeyError, match="private key"):
        _resolve_pubkey(str(key))


def test_a_missing_key_file_is_still_just_missing(tmp_path):
    assert _resolve_pubkey(str(tmp_path / "nope.pub")) is None
    assert _resolve_pubkey(str(tmp_path)) is None  # a folder is not a key


def test_a_good_key_file_is_used_and_described(tmp_path):
    key = tmp_path / "id_ed25519.pub"
    key.write_text(PUBLIC + "\n")
    assert _resolve_pubkey(str(key)) == key
    summary = pubkey_summary(key)
    assert summary.startswith("ssh-ed25519 SHA256:") and summary.endswith("tech@bench")


def test_a_key_is_not_fetched_over_plain_http(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("fetched over http"))
    with pytest.raises(PublicKeyError, match="plain http"):
        _resolve_pubkey("http://keys.example/tech.pub")


class _Reply:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def test_a_web_page_is_not_a_key(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Reply("<html>Sign in</html>"))
    with pytest.raises(PublicKeyError, match="does not contain"):
        _resolve_pubkey("https://keys.example/tech.pub")


def test_the_first_key_from_a_url_is_used(monkeypatch):
    import httpx

    second = PUBLIC.replace("tech@bench", "other@bench")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Reply(f"{PUBLIC}\n{second}\n"))
    path = _resolve_pubkey("https://keys.example/tech.keys")
    try:
        assert path.read_text() == PUBLIC + "\n"
    finally:
        path.unlink()


def test_a_url_that_does_not_answer_is_no_key(monkeypatch):
    import httpx

    def down(*a, **k):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx, "get", down)
    assert _resolve_pubkey("https://keys.example/tech.pub") is None


def test_provisioning_refuses_a_private_key_before_contact(monkeypatch, tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text(PRIVATE)

    def touched(*a, **k):
        raise AssertionError("the device was contacted")

    for name in ("_login_state", "CrestronSSH", "sftp_upload"):
        monkeypatch.setattr(provisioning, name, touched)
    monkeypatch.setattr(CrestronFirstBoot, "try_create_account", staticmethod(touched))
    success, tracker, results = provisioning.provision_device(
        Device(ip="10.0.0.5"), "admin", "pw", Config(pubkey_file=str(key)), None,
        headless=True)
    assert not success
    assert tracker.statuses[1] == "fail"
    assert "private key" in tracker.details[1] and "nothing was sent" in tracker.details[1]
    assert "pubkey_error" in results


# ── the self-update ───────────────────────────────────────────────────── #

BASE = f"https://github.com/{updater.GITHUB_REPO}/releases/download/v9.9.9/"


def test_reading_a_sha256sum_listing():
    listing = ("a" * 64 + "  crestron-setup-macos\n"
               + "b" * 64 + " *crestron-setup-windows.exe\n"
               + "not a line\n")
    assert updater.parse_checksums(listing, "crestron-setup-macos") == "a" * 64
    assert updater.parse_checksums(listing, "crestron-setup-windows.exe") == "b" * 64
    assert updater.parse_checksums(listing, "crestron-setup-linux") is None
    # A name that merely ends the same way is not a match.
    assert updater.parse_checksums("c" * 64 + "  evil-crestron-setup-macos\n",
                                   "crestron-setup-macos") is None


class _Json:
    def __init__(self, data=None, text=""):
        self._data, self.text = data, text

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _Stream:
    def __init__(self, body):
        self.body = body
        self.headers = {"content-length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_bytes(self, _size):
        yield self.body


@pytest.fixture
def release(monkeypatch, tmp_path):
    """A fake latest release and a fake installed program to replace."""
    exe = tmp_path / "bin" / "crestron-setup"
    exe.parent.mkdir()
    exe.write_bytes(b"old program")
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(updater.platform, "system", lambda: "Darwin")
    fetched: list[str] = []

    def _publish(body=b"new program", listed=None, checksums=True, asset_url=None):
        name = "crestron-setup-macos"
        assets = [{"name": name, "browser_download_url": asset_url or BASE + name}]
        if checksums:
            assets.append({"name": "checksums.txt",
                           "browser_download_url": BASE + "checksums.txt"})
        digest = hashlib.sha256(body).hexdigest() if listed is None else listed

        def get(url, **_k):
            fetched.append(url)
            if url == updater.RELEASES_API:
                return _Json({"tag_name": "v9.9.9", "assets": assets})
            return _Json(text=f"{digest}  {name}\n")

        def stream(_method, url, **_k):
            fetched.append(url)
            return _Stream(body)

        monkeypatch.setattr(updater.httpx, "get", get)
        monkeypatch.setattr(updater.httpx, "stream", stream)
        out = io.StringIO()
        ok = updater.self_update(Console(file=out, width=200))
        return ok, out.getvalue(), exe, fetched

    return _publish


def test_an_update_that_matches_its_checksum_is_installed(release):
    ok, _, exe, _ = release()
    assert ok
    assert exe.read_bytes() == b"new program"
    assert [p.name for p in exe.parent.iterdir()] == ["crestron-setup"]


def test_an_update_that_does_not_match_is_thrown_away(release):
    ok, output, exe, _ = release(listed="0" * 64)
    assert not ok
    assert "does not match the release checksum" in output
    assert exe.read_bytes() == b"old program"
    assert [p.name for p in exe.parent.iterdir()] == ["crestron-setup"]


def test_a_release_without_checksums_is_not_installed(release):
    ok, output, exe, fetched = release(checksums=False)
    assert not ok and "Cannot verify the update" in output
    assert exe.read_bytes() == b"old program"
    assert fetched == [updater.RELEASES_API], "the program was downloaded anyway"


def test_a_release_that_does_not_list_this_program_is_not_installed(release):
    ok, output, exe, _ = release(listed="")
    assert not ok and "no entry for crestron-setup-macos" in output
    assert exe.read_bytes() == b"old program"


def test_an_update_from_somewhere_else_is_not_downloaded(release):
    ok, output, exe, fetched = release(
        asset_url="https://downloads.example/crestron-setup-macos")
    assert not ok and "Not updated" in output
    assert exe.read_bytes() == b"old program"
    assert fetched == [updater.RELEASES_API]


def test_login_ok_is_still_ok():
    """Guard: the new state did not disturb the old ones."""
    assert {LOGIN_OK, LOGIN_KEY_CHANGED, ssh.LOGIN_REFUSED, ssh.LOGIN_UNREACHABLE} == {
        "ok", "key-changed", "refused", "unreachable"}
