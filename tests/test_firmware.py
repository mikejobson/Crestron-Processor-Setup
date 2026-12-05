"""Tests for firmware handling: what is downloaded, what is trusted, and
when a package is allowed anywhere near a device.  No network, no device.
"""

from __future__ import annotations

import hashlib
import io
import threading
import time
import zipfile

import httpx
import pytest

from crestron_setup import firmware, provisioning
from crestron_setup.firmware import (
    FirmwareServerInfo,
    find_local_firmware,
    firmware_file_problem,
    is_version,
    locate_firmware,
    plan_firmware,
    safe_firmware_name,
    version_compare,
)
from crestron_setup.models import Config, Device, FirmwareSource, Profile, resolve_profile
from crestron_setup.ssh import ConnectionLost


def package(version="2.8006.00284.01", models=("MC4", "CP4")) -> bytes:
    """A minimal firmware package: a ZIP with a ~.package.ini inside."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "~.package.ini",
            f"Version={version}\n"
            f"DeviceSelectionLogic=model_is_one_of,{','.join(models)}\n",
        )
        zf.writestr("payload.bin", b"\x00" * 2048)
    return buf.getvalue()


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """An empty cache and an empty firmware_dir, both under tmp_path."""
    cache = tmp_path / "cache"
    local = tmp_path / "local"
    local.mkdir()
    monkeypatch.setattr(firmware, "_cache_dir", lambda: cache)
    return cache, local, Config(firmware_dir=str(local))


class FakeStream:
    """Stand-in for the object httpx.stream() yields."""

    def __init__(self, body=b"", headers=None, status=200, fail_after=None):
        self.body, self.status, self.fail_after = body, status, fail_after
        self.headers = {"content-length": str(len(body)), **(headers or {})}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            request = httpx.Request("GET", "https://fw.test/x")
            raise httpx.HTTPStatusError(
                "bad", request=request,
                response=httpx.Response(self.status, request=request))

    def iter_bytes(self, chunk_size=65536):
        sent = 0
        for i in range(0, len(self.body), 512):
            if self.fail_after is not None and sent >= self.fail_after:
                raise httpx.ReadError("connection reset")
            chunk = self.body[i:i + 512]
            sent += len(chunk)
            yield chunk


@pytest.fixture
def serve(monkeypatch):
    """Make httpx.stream return a canned response; record the calls."""
    calls: list[str] = []

    def _set(stream):
        def _stream(method, url, **kwargs):
            calls.append(url)
            return stream

        monkeypatch.setattr(firmware.httpx, "stream", _stream)
        return calls

    return _set


def leftovers(cache):
    return sorted(p.name for p in cache.iterdir()) if cache.exists() else []


# ── versions ──────────────────────────────────────────────────────────── #


@pytest.mark.parametrize("a, b, expected", [
    ("2.8006.00284.01", "2.8006.00284.01", 0),
    ("1.10", "1.2", 1),
    ("1.2", "1.10", -1),
    ("1.0.0", "1", 0),
    ("3", "2.9999", 1),
])
def test_versions_compare_numerically(a, b, expected):
    assert version_compare(a, b) == expected


@pytest.mark.parametrize("a, b", [
    ("", "1.0"), ("1.0", ""), ("unknown", "1.0"), ("1.2_r3", "1.2"),
    ("1..2", "1.2"), ("v1.2", "1.2"), ("1.2.", "1.2"),
])
def test_comparing_odd_text_never_raises(a, b):
    assert version_compare(a, b) in (-1, 0, 1)


@pytest.mark.parametrize("value, expected", [
    ("2.8006.00284.01", True), ("3", True),
    ("", False), ("unknown", False), ("1.2_r3", False), ("1..2", False),
    ("v1.2", False), ("1.2.", False),
])
def test_is_version(value, expected):
    assert is_version(value) is expected


# ── names that come from a server ─────────────────────────────────────── #


@pytest.mark.parametrize("name, expected", [
    ("mc4_2.8006.00284.01.puf", "mc4_2.8006.00284.01.puf"),
    ("DM-NVX-36x_7.4.zip", "DM-NVX-36x_7.4.zip"),
    ("../../../.ssh/authorized_keys", "fallback.puf"),
    ("..\\..\\Startup\\evil.puf", "evil.puf"),
    ("/etc/cron.d/job.puf", "job.puf"),
    (".hidden.puf", "fallback.puf"),
    ("update.sh", "fallback.puf"),
    ("a..b.puf", "fallback.puf"),
    ("", "fallback.puf"),
    ("x" * 300 + ".puf", "fallback.puf"),
])
def test_server_supplied_names_stay_inside_the_cache(name, expected):
    result = safe_firmware_name(name, "fallback.puf")
    assert result == expected
    assert "/" not in result and "\\" not in result


# ── is this file fit to send? ─────────────────────────────────────────── #


def test_a_complete_package_for_the_model_is_accepted(tmp_path):
    path = tmp_path / "mc4.puf"
    path.write_bytes(package())
    assert firmware_file_problem(path, "mc4") is None


def test_a_truncated_package_is_refused(tmp_path):
    path = tmp_path / "mc4.puf"
    path.write_bytes(package()[:900])
    assert "truncated" in firmware_file_problem(path)


def test_a_package_for_another_model_is_refused(tmp_path):
    path = tmp_path / "tsw.puf"
    path.write_bytes(package(models=("TSW-1070", "TSW-770")))
    assert "not MC4" in firmware_file_problem(path, "MC4")


def test_a_truncated_file_is_never_a_candidate(dirs):
    _cache, local, config = dirs
    (local / "mc4_9.9.9.puf").write_bytes(package()[:900])
    assert find_local_firmware("MC4", config) == (None, "")


def test_the_newest_local_package_wins(dirs):
    _cache, local, config = dirs
    (local / "a.puf").write_bytes(package("2.7000.00001"))
    (local / "b.puf").write_bytes(package("2.8006.00284.01"))
    (local / "c.puf").write_bytes(package("2.800.5"))
    path, version = find_local_firmware("MC4", config)
    assert (path.name, version) == ("b.puf", "2.8006.00284.01")


# ── downloads ─────────────────────────────────────────────────────────── #


SOURCE = {"MC4": FirmwareSource(url="https://fw.test/dl/mc4_latest.puf?sig=abc")}


def test_a_download_lands_in_the_cache_complete(dirs, serve):
    cache, local, config = dirs
    config.firmware_urls = dict(SOURCE)
    serve(FakeStream(package()))
    path, message = firmware.download_firmware_quiet("MC4", config)
    assert message == "downloaded"
    assert path == cache / "mc4_latest.puf"
    assert leftovers(cache) == ["mc4_latest.puf"]


def test_an_interrupted_download_leaves_nothing_behind(dirs, serve):
    cache, local, config = dirs
    config.firmware_urls = dict(SOURCE)
    serve(FakeStream(package(), fail_after=1024))
    path, message = firmware.download_firmware_quiet("MC4", config)
    assert path is None and "Download failed" in message
    assert leftovers(cache) == []


def test_an_interrupted_download_does_not_destroy_the_last_good_copy(dirs, serve):
    cache, local, config = dirs
    config.firmware_urls = dict(SOURCE)
    cache.mkdir()
    good = package("2.7000.00001")
    (cache / "mc4_latest.puf").write_bytes(good)
    serve(FakeStream(package(), fail_after=1024))
    firmware.download_firmware_quiet("MC4", config)
    assert (cache / "mc4_latest.puf").read_bytes() == good


def test_an_error_page_is_not_saved_as_firmware(dirs, serve):
    cache, local, config = dirs
    config.firmware_urls = dict(SOURCE)
    serve(FakeStream(b"<html>Sign in to continue</html>"))
    path, message = firmware.download_firmware_quiet("MC4", config)
    assert path is None and "not a complete firmware package" in message
    assert leftovers(cache) == []


def test_an_http_error_is_reported(dirs, serve):
    cache, local, config = dirs
    config.firmware_urls = dict(SOURCE)
    serve(FakeStream(b"", status=403))
    assert firmware.download_firmware_quiet("MC4", config) == (
        None, "HTTP 403")


def test_a_hostile_content_disposition_cannot_leave_the_cache(dirs, serve):
    cache, local, config = dirs
    config.firmware_urls = dict(SOURCE)
    serve(FakeStream(package(), headers={
        "content-disposition": 'attachment; filename="../../outside.puf"'}))
    path, _ = firmware.download_firmware_quiet("MC4", config)
    assert path.parent == cache
    assert not (cache.parent.parent / "outside.puf").exists()


def _info(body, **overrides):
    values = dict(version="2.8006.00284.01", filename="mc4_2.8006.00284.01.puf",
                  file_hash=hashlib.sha256(body).hexdigest(), file_size=len(body),
                  download_url="https://fw.test/signed", compatible_models=["MC4"])
    values.update(overrides)
    return FirmwareServerInfo(**values)


def test_a_server_download_is_verified_against_its_hash(dirs, serve):
    cache, _local, _config = dirs
    body = package()
    serve(FakeStream(body))
    path, message = firmware.download_from_server(_info(body))
    assert message == "downloaded" and path.read_bytes() == body


def test_a_hash_mismatch_is_refused_and_nothing_is_kept(dirs, serve):
    cache, _local, _config = dirs
    body = package()
    serve(FakeStream(body))
    path, message = firmware.download_from_server(_info(body, file_hash="0" * 64))
    assert path is None and "Hash mismatch" in message
    assert leftovers(cache) == []


def test_a_cached_file_with_the_right_hash_is_not_downloaded_again(dirs, serve):
    cache, _local, _config = dirs
    body = package()
    cache.mkdir()
    (cache / "mc4_2.8006.00284.01.puf").write_bytes(body)
    calls = serve(FakeStream(body))
    path, message = firmware.download_from_server(
        _info(body, file_hash=hashlib.sha256(body).hexdigest().upper()))
    assert message == "cached" and calls == []


def test_a_server_supplied_path_is_not_followed(dirs, serve):
    cache, _local, _config = dirs
    body = package()
    serve(FakeStream(body))
    path, _ = firmware.download_from_server(_info(body, filename="../../etc/x.puf"))
    assert path.parent == cache


def test_devices_of_one_model_share_a_single_download(dirs, monkeypatch):
    cache, _local, config = dirs
    downloads = []

    def slow_download(model, cfg):
        downloads.append(model)
        time.sleep(0.1)
        cache.mkdir(exist_ok=True)
        path = cache / "mc4.puf"
        path.write_bytes(package())
        return path, "downloaded"

    monkeypatch.setattr(firmware, "download_firmware_quiet", slow_download)
    found = []
    threads = [threading.Thread(
        target=lambda: found.append(locate_firmware("MC4", config)))
        for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(downloads) == 1
    assert all(path and path.name == "mc4.puf" for path, _v, _m in found)


# ── the decision ──────────────────────────────────────────────────────── #


@pytest.fixture
def one_package(dirs):
    _cache, local, config = dirs
    (local / "mc4.puf").write_bytes(package("2.8006.00284.01"))
    return config


def test_newer_firmware_is_installed(one_package):
    plan = plan_firmware("MC4", "2.7000.00001", one_package)
    assert plan.action == "install" and plan.path.name == "mc4.puf"
    assert plan.version == "2.8006.00284.01"


def test_the_same_version_is_left_alone(one_package):
    assert plan_firmware("MC4", "2.8006.00284.01", one_package).action == "current"


def test_a_device_on_newer_firmware_is_never_downgraded(one_package):
    plan = plan_firmware("MC4", "2.9000.00001", one_package)
    assert plan.action == "current" and "older" in plan.detail


@pytest.mark.parametrize("current", ["", "unknown", "2.x"])
def test_an_unreadable_installed_version_means_hands_off(one_package, current):
    plan = plan_firmware("MC4", current, one_package)
    assert plan.action == "skip" and "left alone" in plan.detail


def test_no_model_means_hands_off(one_package):
    assert plan_firmware("", "2.7000.00001", one_package).action == "skip"


def test_a_package_with_no_readable_version_is_not_installed(dirs):
    _cache, local, config = dirs
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("payload.bin", b"x")
    (local / "mc4_latest.puf").write_bytes(buf.getvalue())
    plan = plan_firmware("MC4", "2.7000.00001", config)
    assert plan.action == "skip"


def test_a_dry_run_downloads_nothing(dirs, monkeypatch):
    _cache, _local, config = dirs
    config.firmware_urls = dict(SOURCE)

    def explode(*a, **k):
        raise AssertionError("a dry run downloaded firmware")

    monkeypatch.setattr(firmware, "download_firmware_quiet", explode)
    monkeypatch.setattr(firmware.httpx, "stream", explode)
    plan = plan_firmware("MC4", "2.7000.00001", config, download=False)
    assert plan.action == "skip" and "would download" in plan.detail


def test_a_dry_run_reads_the_version_from_the_firmware_server(dirs, monkeypatch):
    _cache, _local, config = dirs
    config.firmware_server = "https://fw.test/api"
    monkeypatch.setattr(firmware, "query_firmware_server",
                        lambda model, url: _info(b"", version="2.8006.00284.01"))
    plan = plan_firmware("MC4", "2.7000.00001", config, download=False)
    assert plan.action == "install" and plan.path is None


# ── sending it ────────────────────────────────────────────────────────── #


class Shell:
    reply: object = ""
    opened = 0

    def __init__(self, *a, **k):
        type(self).opened += 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def send_command(self, cmd, timeout=None, label="", check=False):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def shell(monkeypatch):
    Shell.reply, Shell.opened = "", 0
    monkeypatch.setattr(provisioning, "CrestronSSH", Shell)
    return Shell


def test_a_failed_upload_does_not_start_an_install(monkeypatch, shell, tmp_path):
    monkeypatch.setattr(provisioning, "sftp_upload", lambda *a, **k: False)
    started, detail = provisioning.install_firmware("h", "u", "p", tmp_path / "x.puf")
    assert not started and "Upload failed" in detail
    assert shell.opened == 0


def test_the_session_dropping_after_puf_is_the_expected_outcome(monkeypatch, shell, tmp_path):
    monkeypatch.setattr(provisioning, "sftp_upload", lambda *a, **k: True)
    shell.reply = ConnectionLost("gone")
    started, detail = provisioning.install_firmware("h", "u", "p", tmp_path / "x.puf")
    assert started and "restart" in detail


def test_a_device_that_refuses_the_package_is_a_failure(monkeypatch, shell, tmp_path):
    monkeypatch.setattr(provisioning, "sftp_upload", lambda *a, **k: True)
    shell.reply = "ERROR: Invalid package"
    started, detail = provisioning.install_firmware("h", "u", "p", tmp_path / "x.puf")
    assert not started and "Invalid package" in detail


# ── provisioning leaves firmware alone by default ─────────────────────── #


@pytest.fixture
def provision(monkeypatch, shell):
    planned = []

    def plan(model, current, config, download=True):
        planned.append((model, current, download))
        return firmware.FirmwarePlan("current", "Already at v1")

    shell.reply = " PUF: 2.8006.00284.01"
    shell.model = "MC4"
    monkeypatch.setattr(provisioning, "plan_firmware", plan)
    monkeypatch.setattr(provisioning, "_login_state", lambda *a, **k: "ok")
    monkeypatch.setattr(provisioning, "_resolve_pubkey", lambda _p: None)
    monkeypatch.setattr(provisioning.time, "sleep", lambda _s: None)

    def _run(config, **kwargs):
        success, tracker, _ = provisioning.provision_device(
            Device(ip="10.0.0.5"), "admin", "pw", config, None,
            headless=True, skip_reboot=True, **kwargs)
        return success, tracker, planned

    return _run


@pytest.mark.parametrize("dry_run", [False, True])
def test_firmware_is_not_touched_unless_asked_for(provision, dry_run):
    success, tracker, planned = provision(Config(), dry_run=dry_run)
    assert success
    assert tracker.statuses[5] == "skip"
    assert tracker.details[5] == provisioning.FIRMWARE_NOT_REQUESTED
    assert planned == []


def test_firmware_is_considered_when_asked_for(provision):
    _success, tracker, planned = provision(Config(install_firmware=True))
    assert planned == [("MC4", "2.8006.00284.01", True)]
    assert tracker.statuses[5] == "ok"


def test_a_dry_run_plans_firmware_without_downloading(provision):
    _success, _tracker, planned = provision(Config(install_firmware=True), dry_run=True)
    assert planned == [("MC4", "2.8006.00284.01", False)]


def test_a_profile_keeps_every_setting_it_does_not_override():
    config = Config(install_firmware=True, ssh_key_auth=False,
                    default_username="installer", web_port=8080)
    config.profiles["panels"] = Profile(web_port=80)
    effective = resolve_profile("panels", config).config
    assert effective.web_port == 80
    assert effective.install_firmware is True
    assert effective.ssh_key_auth is False
    assert effective.default_username == "installer"
