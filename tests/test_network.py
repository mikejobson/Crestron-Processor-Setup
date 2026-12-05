"""Tests for network settings: a wrong address takes a processor off the
network, so nothing is sent until the settings agree with each other, and a
static address only counts once the device answers on it.
"""

from __future__ import annotations

import pytest

from crestron_setup import cli, provisioning
from crestron_setup.models import (
    Config,
    Device,
    NetworkConfig,
    host_address_problem,
    hostname_problem,
    subnet_mask_problem,
    validate_network,
)
from crestron_setup.provisioning import _StepTracker, network_commands
from crestron_setup.ssh import (
    LOGIN_OK,
    LOGIN_REFUSED,
    LOGIN_UNREACHABLE,
    ConnectionLost,
    CrestronError,
)


def static(**overrides) -> NetworkConfig:
    values = dict(mode="static", ip_address="192.168.10.50",
                  subnet_mask="255.255.255.0", gateway="192.168.10.1")
    values.update(overrides)
    return NetworkConfig(**values)


# ── validation ────────────────────────────────────────────────────────── #


def test_consistent_static_settings_pass():
    assert validate_network(static(dns_servers=["192.168.10.1", "1.1.1.1"])) == []


def test_dhcp_needs_nothing():
    assert validate_network(NetworkConfig(mode="dhcp")) == []
    assert validate_network(NetworkConfig(mode="dhcp", hostname="ROOM-12-CP4")) == []


@pytest.mark.parametrize("overrides, expected", [
    ({"gateway": "192.168.11.1"}, "not in the device's subnet"),
    ({"gateway": "192.168.10.50"}, "same as the device's own address"),
    ({"gateway": "192.168.10.255"}, "not a usable address"),
    ({"gateway": "192.168.10.0"}, "not a usable address"),
    ({"gateway": "gateway"}, "not an IPv4 address"),
    ({"ip_address": "192.168.10.0"}, "network address"),
    ({"ip_address": "192.168.10.255"}, "broadcast address"),
    ({"ip_address": "192.168.10.256"}, "not an IPv4 address"),
    ({"ip_address": "192.168.010.50"}, "not an IPv4 address"),
    ({"ip_address": "192.168.10"}, "not an IPv4 address"),
    ({"ip_address": "192.168.10.50 /now"}, "not an IPv4 address"),
    ({"ip_address": "127.0.0.1"}, "cannot be assigned"),
    ({"ip_address": "224.0.0.5"}, "cannot be assigned"),
    ({"ip_address": "169.254.3.4"}, "cannot be assigned"),
    ({"ip_address": "0.0.0.0"}, "cannot be assigned"),
    ({"subnet_mask": "255.255.0.255"}, "not contiguous"),
    ({"subnet_mask": "0.0.0.0"}, "no usable device addresses"),
    ({"subnet_mask": "255.255.255.255"}, "no usable device addresses"),
    ({"subnet_mask": "24"}, "not a subnet mask"),
    ({"dns_servers": ["8.8.8"]}, "DNS server"),
    ({"dns_servers": ["8.8.8.8", "8.8.8.8"]}, "listed twice"),
    ({"hostname": "room 12"}, "Hostname must be"),
    ({"hostname": "-cp4"}, "Hostname must be"),
    ({"hostname": "cp4\rREBOOT"}, "Hostname must be"),
])
def test_inconsistent_settings_are_named(overrides, expected):
    problems = validate_network(static(**overrides))
    assert any(expected in p for p in problems), problems


def test_a_wide_subnet_is_handled():
    net = static(ip_address="10.4.200.9", subnet_mask="255.255.0.0", gateway="10.4.0.1")
    assert validate_network(net) == []


def test_every_problem_is_reported_together():
    problems = validate_network(static(ip_address="nope", gateway="nope"))
    assert len(problems) == 2


def test_field_checks_used_by_the_prompts():
    assert host_address_problem("10.0.0.5") is None
    assert subnet_mask_problem("255.255.252.0") is None
    assert hostname_problem("CP4-BOARDROOM") is None
    assert hostname_problem("a" * 65)


# ── the command list ──────────────────────────────────────────────────── #


def test_the_switch_that_activates_the_settings_comes_last():
    cmds = [c for c, _ in network_commands(static(hostname="CP4-A",
                                                  dns_servers=["1.1.1.1"]))]
    assert cmds == [
        "HOSTNAME CP4-A",
        "IPADDRESS 0 192.168.10.50",
        "IPMASK 0 255.255.255.0",
        "DEFROUTER 0 192.168.10.1",
        "ADDDNS 1.1.1.1",
        "DHCP 0 OFF /now",
    ]


def test_dhcp_commands():
    cmds = [c for c, _ in network_commands(NetworkConfig(mode="dhcp", hostname="X1"))]
    assert cmds == ["HOSTNAME X1", "DHCP 0 ON /now"]


# ── applying ──────────────────────────────────────────────────────────── #


class Shell:
    """Scripted console: replies by command prefix, records what was sent."""

    model = "MC4"
    replies: dict = {}
    sent: list = []
    opened: list = []

    def __init__(self, host, *a, **k):
        type(self).opened.append(host)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def send_command(self, cmd, timeout=None, label="", check=False):
        type(self).sent.append(cmd)
        reply = next((r for prefix, r in self.replies.items()
                      if cmd.upper().startswith(prefix)), "")
        if isinstance(reply, Exception):
            raise reply
        return reply


class _Live:
    def update(self, _t):
        pass


@pytest.fixture
def apply(monkeypatch):
    Shell.replies, Shell.sent, Shell.opened = {}, [], []
    logins: list[str] = []
    monkeypatch.setattr(provisioning, "CrestronSSH", Shell)
    monkeypatch.setattr(provisioning.time, "sleep", lambda _s: None)
    monkeypatch.setattr(provisioning, "_resolves_to", lambda host: host)

    def _run(net, replies=None, states=(LOGIN_OK,), pings=()):
        Shell.replies = replies or {"DHCP": ConnectionLost("moved")}
        queue = list(states)

        def login(host, *a, **k):
            logins.append(host)
            return queue.pop(0) if queue else LOGIN_UNREACHABLE

        monkeypatch.setattr(provisioning, "_login_state", login)
        monkeypatch.setattr(provisioning, "_ping", lambda host: host in pings)
        tracker = _StepTracker("h", list(provisioning.PHASE_NAMES))
        results: dict[str, str] = {}
        moved = provisioning._apply_network(
            "192.168.10.20", "admin", "pw", net, Config(), tracker, _Live(), results)
        return moved, tracker, logins

    _run.logins = logins
    return _run


def test_a_static_address_counts_once_the_device_answers_on_it(apply):
    moved, tracker, logins = apply(
        static(), states=[LOGIN_UNREACHABLE, LOGIN_UNREACHABLE, LOGIN_OK])
    assert moved == "192.168.10.50"
    assert logins == ["192.168.10.50"] * 3
    assert tracker.statuses[3] == "ok" and "answering" in tracker.details[3]
    assert Shell.sent[-1] == "DHCP 0 OFF /now"


def test_an_address_that_already_answers_is_not_assigned(apply):
    with pytest.raises(CrestronError, match="already answers"):
        apply(static(), pings=("192.168.10.50",))
    assert Shell.opened == [] and Shell.sent == []


def test_keeping_the_address_the_device_already_has_is_not_a_conflict(apply):
    moved, _tracker, _logins = apply(
        static(ip_address="192.168.10.20"), pings=("192.168.10.20",))
    assert moved == "192.168.10.20"


def test_a_rejected_address_stops_before_dhcp_is_switched_off(apply):
    with pytest.raises(CrestronError):
        apply(static(), replies={"IPMASK": "ERROR: Bad or Incomplete Command"})
    assert "DHCP 0 OFF /now" not in Shell.sent
    assert "DEFROUTER 0 192.168.10.1" not in Shell.sent


def test_no_answer_on_the_new_address_fails_the_step(monkeypatch, apply):
    monkeypatch.setattr(provisioning, "ADDRESS_CHANGE_TIMEOUT", 0)
    with pytest.raises(CrestronError, match="nothing answered at 192.168.10.50"):
        apply(static(), states=[LOGIN_UNREACHABLE])


def test_a_refused_login_on_the_new_address_is_not_retried(apply):
    with pytest.raises(CrestronError, match="refused the login"):
        apply(static(), states=[LOGIN_REFUSED, LOGIN_OK])
    assert apply.logins == ["192.168.10.50"]


def test_dhcp_is_reported_with_a_note_when_the_session_ends(apply):
    moved, tracker, logins = apply(NetworkConfig(mode="dhcp"))
    assert moved == "" and logins == []
    assert "lease may have moved" in tracker.details[3]


# ── provisioning refuses bad settings up front ────────────────────────── #


@pytest.mark.parametrize("dry_run", [False, True])
def test_bad_settings_stop_the_run_before_the_device_is_contacted(monkeypatch, dry_run):
    def touched(*a, **k):
        raise AssertionError("the device was contacted")

    for name in ("_login_state", "CrestronSSH", "sftp_upload", "_ping", "_resolve_pubkey"):
        monkeypatch.setattr(provisioning, name, touched)

    device = Device(ip="192.168.10.20", network=static(gateway="10.0.0.1"))
    success, tracker, results = provisioning.provision_device(
        device, "admin", "pw", Config(), None, headless=True, dry_run=dry_run)
    assert not success
    assert tracker.statuses[3] == "fail"
    assert "not in the device's subnet" in tracker.details[3]
    assert tracker.statuses[0] == "pending"
    assert "network_problems" in results


def test_the_dry_run_plans_exactly_what_the_run_sends(monkeypatch):
    Shell.replies, Shell.sent, Shell.opened = {"VER": " PUF: 2.8006.00284.01"}, [], []
    monkeypatch.setattr(provisioning, "CrestronSSH", Shell)
    monkeypatch.setattr(provisioning, "_login_state", lambda *a, **k: LOGIN_OK)
    monkeypatch.setattr(provisioning, "_resolve_pubkey", lambda _p: None)
    monkeypatch.setattr(provisioning, "_ping", lambda _h: False)
    monkeypatch.setattr(provisioning.time, "sleep", lambda _s: None)

    net = static(hostname="CP4-A", dns_servers=["1.1.1.1"])
    _ok, _tracker, results = provisioning.provision_device(
        Device(ip="192.168.10.20", network=net), "admin", "pw", Config(), None,
        headless=True, dry_run=True, skip_reboot=True)
    planned = results["planned_commands"].splitlines()
    wanted = [c for c, _ in network_commands(net)]
    assert planned[-len(wanted):] == wanted


def test_ping_never_passes_an_option_to_the_system_command(monkeypatch):
    def run(*a, **k):
        raise AssertionError("ping was run")

    monkeypatch.setattr(provisioning.subprocess, "run", run)
    assert provisioning._ping("-f") is False
    assert provisioning._ping("") is False


# ── the prompt ────────────────────────────────────────────────────────── #


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


def _prompt(monkeypatch, answers):
    queue = list(answers)

    def take(*args, **kwargs):
        assert queue, f"asked for more input than scripted: {args[:1]}"
        return _Answer(queue.pop(0))

    for name in ("select", "text", "confirm"):
        monkeypatch.setattr(cli.questionary, name, take)
    result = cli._prompt_network_config("10.0.0.5")
    assert not queue, f"unused answers: {queue}"
    return result


def test_the_prompt_asks_again_when_the_settings_disagree(monkeypatch):
    net = _prompt(monkeypatch, [
        "static", "",
        "192.168.10.50", "255.255.255.0", "192.168.11.1", "",   # gateway off-subnet
        True,
        "192.168.10.50", "255.255.255.0", "192.168.10.1", "1.1.1.1, 8.8.8.8",
    ])
    assert net.gateway == "192.168.10.1"
    assert net.dns_servers == ["1.1.1.1", "8.8.8.8"]


def test_the_prompt_can_be_abandoned(monkeypatch):
    assert _prompt(monkeypatch, [
        "static", "", "192.168.10.50", "255.255.255.0", "192.168.11.1", "", False,
    ]) is None


def test_the_prompt_trims_what_was_typed(monkeypatch):
    net = _prompt(monkeypatch, [
        "static", " CP4-A ", " 192.168.10.50 ", "255.255.255.0 ", " 192.168.10.1", "",
    ])
    assert (net.hostname, net.ip_address, net.gateway) == (
        "CP4-A", "192.168.10.50", "192.168.10.1")
