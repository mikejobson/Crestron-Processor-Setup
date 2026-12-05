"""Tests for config loading, saving, and the shipped example file."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from crestron_setup import config as config_module
from crestron_setup.config import ConfigError, load_config, save_config, setting_problem
from crestron_setup.models import (
    SKIP,
    Config,
    Profile,
    UnknownProfileError,
    resolve_profile,
    setting_warnings,
)

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """Run load/save against a temp directory, not the developer's real config."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_module, "_config_path",
                        lambda: tmp_path / "saved" / "config.yaml")
    return tmp_path


def _write(tmp_path: Path, data: dict) -> None:
    (tmp_path / "config.yaml").write_text(yaml.dump(data))


# ── defaults ─────────────────────────────────────────────────────────────── #


def test_defaults_when_no_config_file(isolated_config):
    cfg = load_config()

    assert cfg.timezone == "33"
    assert cfg.ntp_server == "pool.ntp.org"
    assert cfg.discovery_timeout == 5
    assert cfg.discovery_broadcast_count == 3
    assert cfg.discovery_probe_timeout == 10.0
    assert cfg.discovery_probe_workers == 16


def test_config_dataclass_defaults_match_loader_defaults(isolated_config):
    """A missing key must land on the same value as the dataclass default."""
    loaded, default = load_config(), Config()

    for field in ("discovery_timeout", "discovery_broadcast_count",
                  "discovery_probe_timeout", "discovery_probe_workers"):
        assert getattr(loaded, field) == getattr(default, field), field


# ── discovery / probe settings ───────────────────────────────────────────── #


def test_discovery_probe_settings_are_read(isolated_config):
    _write(isolated_config, {"discovery": {"timeout": 8, "broadcast_count": 5,
                                           "probe_timeout": 15,
                                           "probe_workers": 32}})
    cfg = load_config()

    assert cfg.discovery_timeout == 8
    assert cfg.discovery_broadcast_count == 5
    assert cfg.discovery_probe_timeout == 15.0
    assert cfg.discovery_probe_workers == 32


@pytest.mark.parametrize("given, expected", [(0, 2.0), (0.5, 2.0), (-5, 2.0),
                                             (2, 2.0), (30, 30.0)])
def test_probe_timeout_is_floored(isolated_config, given, expected):
    """Too small a budget would make every device read as 'not first boot'."""
    _write(isolated_config, {"discovery": {"probe_timeout": given}})

    assert load_config().discovery_probe_timeout == expected


@pytest.mark.parametrize("given, expected", [(0, 1), (-3, 1), (1, 1), (64, 64)])
def test_probe_workers_is_floored(isolated_config, given, expected):
    _write(isolated_config, {"discovery": {"probe_workers": given}})

    assert load_config().discovery_probe_workers == expected


# ── round trip ───────────────────────────────────────────────────────────── #


def test_save_then_load_preserves_probe_settings(isolated_config):
    cfg = load_config()
    cfg.discovery_probe_timeout = 20.0
    cfg.discovery_probe_workers = 48

    saved = save_config(cfg)
    (isolated_config / "config.yaml").write_text(saved.read_text())
    reloaded = load_config()

    assert reloaded.discovery_probe_timeout == 20.0
    assert reloaded.discovery_probe_workers == 48


def test_saved_yaml_nests_probe_settings_under_discovery(isolated_config):
    data = yaml.safe_load(save_config(load_config()).read_text())

    assert set(data["discovery"]) == {"timeout", "broadcast_count",
                                      "probe_timeout", "probe_workers"}


# ── profiles ─────────────────────────────────────────────────────────────── #


def test_resolved_profile_carries_probe_settings_through():
    """resolve_profile() rebuilds Config by hand — easy to drop a field."""
    cfg = Config(discovery_probe_timeout=25.0, discovery_probe_workers=7,
                 profiles={"p": Profile(timezone="1")})

    effective = resolve_profile("p", cfg).config

    assert effective.timezone == "1"
    assert effective.discovery_probe_timeout == 25.0
    assert effective.discovery_probe_workers == 7


def test_profile_parsing_and_skip_sentinel(isolated_config):
    _write(isolated_config, {"profiles": {"panels": {
        "models": ["TSW-*", "TS-*"],
        "timezone": "5",
        "fips_mode": False,
        "extra_commands": ["REBOOT", {"command": "VER", "label": "Version"}],
    }}})
    profile = load_config().profiles["panels"]

    assert profile.matches_model("TSW-1070")
    assert not profile.matches_model("RMC4")
    assert profile.timezone == "5"
    assert profile.fips_mode is SKIP
    assert [c.command for c in profile.extra_commands] == ["REBOOT", "VER"]
    assert profile.extra_commands[1].label == "Version"


# ── the shipped example ──────────────────────────────────────────────────── #


def test_example_config_is_valid_yaml():
    assert isinstance(yaml.safe_load(EXAMPLE.read_text()), dict)


def test_example_config_loads_without_falling_back_to_defaults(isolated_config):
    """Every key in config.example.yaml must actually be honoured."""
    (isolated_config / "config.yaml").write_text(EXAMPLE.read_text())
    example = yaml.safe_load(EXAMPLE.read_text())
    cfg = load_config()

    discovery = example.get("discovery", {})
    assert cfg.discovery_timeout == discovery["timeout"]
    assert cfg.discovery_broadcast_count == discovery["broadcast_count"]
    assert cfg.discovery_probe_timeout == float(discovery["probe_timeout"])
    assert cfg.discovery_probe_workers == discovery["probe_workers"]
    assert cfg.timezone == str(example["timezone"])
    assert cfg.ntp_server == example["ntp_server"]


# ── firmware is opt-in ───────────────────────────────────────────────────── #


def test_firmware_install_is_off_by_default(isolated_config):
    assert load_config().install_firmware is False


@pytest.mark.parametrize("value", [True, False])
def test_firmware_install_follows_the_config(isolated_config, value):
    _write(isolated_config, {"install_firmware": value})
    assert load_config().install_firmware is value


@pytest.mark.parametrize("value", ["yes", "true", 1])
def test_only_a_real_true_or_false_is_accepted_for_firmware_install(isolated_config, value):
    _write(isolated_config, {"install_firmware": value})
    with pytest.raises(ConfigError, match="install_firmware must be true or false"):
        load_config()


def test_firmware_install_survives_a_save(isolated_config):
    save_config(Config(install_firmware=True))
    saved = yaml.safe_load((isolated_config / "saved" / "config.yaml").read_text())
    assert saved["install_firmware"] is True


# ── values are read as they were typed ───────────────────────────────────── #


def _raw(tmp_path: Path, text: str) -> None:
    (tmp_path / "config.yaml").write_text(text)


def problems_of(tmp_path: Path, text: str) -> list[str]:
    _raw(tmp_path, text)
    with pytest.raises(ConfigError) as excinfo:
        load_config()
    return excinfo.value.problems


@pytest.mark.parametrize("written, expected", [
    ("OFF", "OFF"), ("off", "OFF"), ("ON", "ON"), ('"OFF"', "OFF"),
])
def test_an_unquoted_fips_mode_is_text_not_a_boolean(isolated_config, written, expected):
    _raw(isolated_config, f"fips_mode: {written}\n")
    assert load_config().fips_mode == expected


def test_fips_off_in_a_profile_is_a_value_not_a_skip(isolated_config):
    """YAML read `fips_mode: OFF` as false, which here means "do not send"."""
    _raw(isolated_config, "profiles:\n  rack:\n    fips_mode: OFF\n")
    assert load_config().profiles["rack"].fips_mode == "OFF"


def test_false_in_a_profile_still_means_skip(isolated_config):
    _raw(isolated_config, "profiles:\n  panel:\n    fips_mode: false\n    web_port: false\n")
    profile = load_config().profiles["panel"]
    assert profile.fips_mode is SKIP and profile.web_port is SKIP


@pytest.mark.parametrize("written, expected", [
    ("033", "033"), ("33", "33"), ('"004"', "004"), ("010", "010"),
])
def test_a_timezone_with_a_leading_zero_is_not_read_as_octal(isolated_config, written, expected):
    _raw(isolated_config, f"timezone: {written}\n")
    assert load_config().timezone == expected


def test_a_lockout_time_keeps_its_unit(isolated_config):
    _raw(isolated_config, "lockout_time: 5m\nuser_lockout_time: 0\n")
    config = load_config()
    assert (config.lockout_time, config.user_lockout_time) == ("5m", "0")


def test_a_port_written_in_quotes_is_still_a_number(isolated_config):
    _raw(isolated_config, 'web_port: "8081"\n')
    assert load_config().web_port == 8081


# ── a config that cannot be understood is refused ────────────────────────── #


@pytest.mark.parametrize("text, expected", [
    ("secure_webport: 8443\n", "unknown setting 'secure_webport' — did you mean 'secure_web_port'"),
    ("web_port: eighty\n", "web_port must be a whole number"),
    ("web_port: 70000\n", "between 1 and 65535"),
    ("web_port: 8443\nsecure_web_port: 8443\n", "must be different"),
    ("fips_mode: maybe\n", "fips_mode must be ON or OFF"),
    ("fips_mode: false\n", "fips_mode must be text"),
    ("timezone: GMT\n", "timezone must be a timezone number"),
    ("ntp_server: \"pool.ntp.org extra\"\n", "ntp_server must be a host name"),
    ("lockout_time: forever\n", "lockout_time must be a number of minutes or hours"),
    ("login_attempts: lots\n", "login_attempts must be a whole number"),
    ("ssh_key_auth: sometimes\n", "ssh_key_auth must be true or false"),
    ("discovery:\n  timeout: soon\n", "discovery.timeout must be a number"),
    ("discovery:\n  timout: 5\n", "unknown setting 'timout'"),
    ("profiles:\n  p:\n    fips: OFF\n", "profile 'p': unknown setting 'fips'"),
    ("profiles:\n  p:\n    web_port: off\n", "profile 'p': web_port must be a whole number"),
    ("profiles:\n  p:\n    web_port: true\n", "cannot be 'true'"),
    ("profiles:\n  p:\n    models: 5\n", "models must be a list"),
    ("profiles:\n  p:\n    extra_commands:\n      - \"A\\rREBOOT\"\n", "must be one non-empty line"),
    ("profiles:\n  p: nope\n", "must be a mapping of settings"),
    ("- a\n- b\n", "must be a mapping"),
    ("timezone: [unclosed\n", "Not valid YAML"),
])
def test_unusable_configs_are_refused_with_a_reason(isolated_config, text, expected):
    found = problems_of(isolated_config, text)
    assert any(expected in p for p in found), found


def test_every_problem_is_listed_at_once(isolated_config):
    found = problems_of(isolated_config, "web_port: x\nfips_mode: maybe\nbogus: 1\n")
    assert len(found) == 3


def test_the_shipped_example_and_a_saved_config_still_load(isolated_config):
    (isolated_config / "config.yaml").write_text(EXAMPLE.read_text())
    loaded = load_config()
    saved_path = save_config(loaded)
    (isolated_config / "config.yaml").write_text(saved_path.read_text())
    assert load_config() == loaded


def test_text_that_looks_like_a_number_survives_a_save(isolated_config):
    config = Config(timezone="033", fips_mode="OFF", lockout_time="0")
    config.profiles["rack"] = Profile(fips_mode="ON", timezone="004")
    path = save_config(config)
    (isolated_config / "config.yaml").write_text(path.read_text())
    loaded = load_config()
    assert (loaded.timezone, loaded.fips_mode, loaded.lockout_time) == ("033", "OFF", "0")
    assert loaded.profiles["rack"].fips_mode == "ON"
    assert loaded.profiles["rack"].timezone == "004"


def test_setting_problem_is_usable_on_its_own():
    assert setting_problem("web_port", 8080) is None
    assert setting_problem("user_lockout_time", "-1") is None
    assert setting_problem("lockout_time", "1h") is None
    assert setting_problem("web_port", True)


# ── profiles fail closed ─────────────────────────────────────────────────── #


def test_an_unknown_profile_is_an_error_not_the_defaults():
    config = Config()
    config.profiles["touch-panels"] = Profile(fips_mode=SKIP)
    with pytest.raises(UnknownProfileError, match="touch-panel"):
        resolve_profile("touch-panel", config)


@pytest.mark.parametrize("name", [None, "", "default"])
def test_no_profile_means_the_defaults(name):
    resolved = resolve_profile(name, Config())
    assert resolved.name == "default" and resolved.skipped == set()


def test_a_profile_called_default_is_used_if_defined():
    config = Config()
    config.profiles["default"] = Profile(web_port=81)
    assert resolve_profile("default", config).config.web_port == 81


def test_provisioning_refuses_an_unknown_profile_before_contact(monkeypatch):
    from crestron_setup import provisioning
    from crestron_setup.models import Device

    def touched(*a, **k):
        raise AssertionError("the device was contacted")

    for name in ("_login_state", "CrestronSSH", "sftp_upload", "_resolve_pubkey"):
        monkeypatch.setattr(provisioning, name, touched)
    success, tracker, results = provisioning.provision_device(
        Device(ip="10.0.0.5"), "admin", "pw", Config(), None,
        headless=True, profile_name="touch-panel")
    assert not success
    assert tracker.statuses[0] == "fail" and "nothing was sent" in tracker.details[0]
    assert "profile_error" in results


# ── warnings ─────────────────────────────────────────────────────────────── #


def test_fips_on_is_flagged_as_undocumented():
    config = Config(fips_mode="OFF")
    config.profiles["secure"] = Profile(fips_mode="ON")
    (warning,) = setting_warnings(config)
    assert "profile 'secure'" in warning and "FIPSMODE OFF" in warning


def test_unlimited_login_attempts_are_flagged():
    warnings = setting_warnings(Config(login_attempts=0))
    assert any("unlimited console login attempts" in w for w in warnings)


def test_the_default_config_has_no_warnings():
    assert setting_warnings(Config()) == []
