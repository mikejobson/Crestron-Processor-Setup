"""Data models for Crestron processor provisioning."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field, replace
from fnmatch import fnmatch
from typing import Any

# Sentinel indicating a setting should be skipped (not sent to the device).
# In YAML this is represented as ``false``.
SKIP = object()


@dataclass
class NetworkConfig:
    """IP configuration for a device's primary NIC."""

    mode: str = "dhcp"  # "dhcp" or "static"
    hostname: str = ""
    ip_address: str = ""
    subnet_mask: str = "255.255.255.0"
    gateway: str = ""
    dns_servers: list[str] = field(default_factory=list)


_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?$")


def _ipv4(value: str) -> ipaddress.IPv4Address | None:
    """``value`` as an IPv4 address, or None.  ``010.1.1.1`` is not one."""
    try:
        return ipaddress.IPv4Address((value or "").strip())
    except ValueError:
        return None


def hostname_problem(value: str) -> str | None:
    """Why ``value`` cannot be a device hostname, or None."""
    if _HOSTNAME_RE.match(value or ""):
        return None
    return ("Hostname must be 1-64 letters, digits or hyphens, and must not "
            "start or end with a hyphen")


def host_address_problem(value: str) -> str | None:
    """Why ``value`` cannot be a device's own IPv4 address, or None."""
    address = _ipv4(value)
    if address is None:
        return f"'{value}' is not an IPv4 address (four numbers, 0-255, no leading zeros)"
    if (address.is_unspecified or address.is_loopback or address.is_multicast
            or address.is_link_local or address.is_reserved
            or address == ipaddress.IPv4Address("255.255.255.255")):
        return f"{address} cannot be assigned to a device"
    return None


def subnet_mask_problem(value: str) -> str | None:
    """Why ``value`` cannot be a subnet mask, or None."""
    mask = _ipv4(value)
    if mask is None:
        return f"'{value}' is not a subnet mask"
    bits = int(mask)
    inverted = bits ^ 0xFFFFFFFF
    if inverted & (inverted + 1):
        return f"{mask} is not a subnet mask (its 1 bits are not contiguous)"
    prefix = bin(bits).count("1")
    if prefix < 8 or prefix > 30:
        return f"{mask} (/{prefix}) leaves no usable device addresses"
    return None


def validate_network(net: NetworkConfig) -> list[str]:
    """Everything wrong with ``net``, in the order an operator would fix it.

    An empty list means the settings are self-consistent.  A wrong address,
    mask or gateway takes a processor off the network the moment DHCP is
    switched off, so nothing is sent until this returns nothing.
    """
    problems: list[str] = []
    if net.mode not in ("dhcp", "static"):
        return [f"Unknown network mode '{net.mode}'"]

    if net.hostname:
        problem = hostname_problem(net.hostname)
        if problem:
            problems.append(problem)
    if net.mode == "dhcp":
        return problems

    for problem in (host_address_problem(net.ip_address),
                    subnet_mask_problem(net.subnet_mask)):
        if problem:
            problems.append(problem)
    gateway = _ipv4(net.gateway)
    if gateway is None:
        problems.append(f"Gateway '{net.gateway}' is not an IPv4 address")

    for dns in net.dns_servers:
        problem = host_address_problem(dns)
        if problem:
            problems.append(f"DNS server: {problem}")
    if len(set(net.dns_servers)) != len(net.dns_servers):
        problems.append("A DNS server is listed twice")

    if problems:
        return problems

    address = ipaddress.IPv4Address(net.ip_address.strip())
    network = ipaddress.IPv4Network(
        f"{address}/{net.subnet_mask.strip()}", strict=False)
    if address == network.network_address:
        problems.append(f"{address} is the network address of {network}")
    if address == network.broadcast_address:
        problems.append(f"{address} is the broadcast address of {network}")
    if gateway not in network:
        problems.append(
            f"Gateway {gateway} is not in the device's subnet {network}")
    elif gateway == address:
        problems.append("Gateway is the same as the device's own address")
    elif gateway in (network.network_address, network.broadcast_address):
        problems.append(f"Gateway {gateway} is not a usable address in {network}")
    return problems


@dataclass
class Device:
    """A discovered or manually-specified Crestron processor."""

    ip: str
    hostname: str = ""
    model: str = ""
    firmware_version: str = ""
    mac: str = ""
    is_first_boot: bool = False
    # True once is_first_boot holds the answer of a real check, rather than
    # its default.  Provisioning uses it to avoid probing a device twice.
    first_boot_checked: bool = False
    network: NetworkConfig | None = None

    @property
    def display_name(self) -> str:
        parts = [self.hostname or self.ip]
        if self.model:
            parts.append(f"({self.model})")
        return " ".join(parts)


@dataclass
class CommonSettings:
    """Settings that are identical across devices, for pushing in bulk.

    Only fields that are not ``None`` are sent to the device, so a caller can
    push just DNS, or just NTP and timezone, without touching anything else.

    Deliberately carries no per-device identity — no IP address, subnet mask,
    gateway or hostname. Those live on :class:`NetworkConfig` and have to be
    confirmed per device; everything here is safe to fan out unchanged.
    """

    timezone: str | None = None
    ntp_server: str | None = None
    sync_time: bool = False
    dns_servers: list[str] | None = None
    # "replace" reconciles the device's list against dns_servers (removing
    # what is not wanted); "append" only adds.
    dns_mode: str = "replace"
    web_port: int | None = None
    secure_web_port: int | None = None
    user_login_attempts: int | None = None
    user_lockout_time: str | None = None
    login_attempts: int | None = None
    lockout_time: str | None = None
    fips_mode: str | None = None

    @property
    def is_empty(self) -> bool:
        """True when nothing at all would be sent."""
        return not any((
            self.timezone is not None,
            self.ntp_server is not None,
            self.sync_time,
            self.dns_servers is not None,
            self.web_port is not None,
            self.secure_web_port is not None,
            self.user_login_attempts is not None,
            self.user_lockout_time is not None,
            self.login_attempts is not None,
            self.lockout_time is not None,
            self.fips_mode is not None,
        ))

    @property
    def needs_reboot(self) -> bool:
        """True when a setting only takes effect after a reboot."""
        return self.fips_mode is not None


@dataclass
class FirmwareSource:
    """Download location for a model's firmware."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class ExtraCommand:
    """A custom CLI command to run during provisioning."""

    command: str
    label: str = ""


@dataclass
class Profile:
    """A named configuration profile that overrides default settings.

    Fields set to ``None`` inherit from the default config.
    Fields set to the ``SKIP`` sentinel are excluded (command not sent).
    Fields set to a value override the default.
    """

    # Model glob patterns for auto-matching (e.g. ["TSW-*", "TS-*"])
    models: list[str] = field(default_factory=list)
    # Custom commands appended after standard phase-3 configuration
    extra_commands: list[ExtraCommand] = field(default_factory=list)

    # Overridable settings — None means inherit from default
    timezone: str | None | object = None
    ntp_server: str | None | object = None
    pubkey_file: str | None | object = None
    web_port: int | None | object = None
    secure_web_port: int | None | object = None
    user_login_attempts: int | None | object = None
    user_lockout_time: str | None | object = None
    login_attempts: int | None | object = None
    lockout_time: str | None | object = None
    fips_mode: str | None | object = None

    def matches_model(self, model: str) -> bool:
        """Check if this profile's model patterns match a device model."""
        if not self.models:
            return False
        return any(fnmatch(model.upper(), p.upper()) for p in self.models)


# Fields on Profile that correspond to Config settings
PROFILE_SETTING_FIELDS = [
    "timezone", "ntp_server", "pubkey_file", "web_port", "secure_web_port",
    "user_login_attempts", "user_lockout_time", "login_attempts",
    "lockout_time", "fips_mode",
]


@dataclass
class ResolvedProfile:
    """The result of merging a Profile with the default Config.

    Provides effective values for each setting and tracks which are skipped.
    """

    name: str
    config: Config
    skipped: set[str]
    extra_commands: list[ExtraCommand]


class UnknownProfileError(ValueError):
    """A profile was asked for by a name the config does not define."""

    def __init__(self, name: str, known: list[str]):
        self.name = name
        self.known = known
        listed = ", ".join(known) if known else "none are defined"
        super().__init__(f"Profile '{name}' is not in the config ({listed})")


def resolve_profile(profile_name: str | None, config: Config) -> ResolvedProfile:
    """Merge a named profile with default config values.

    Returns a ResolvedProfile with effective config, skipped fields, and
    extra commands.  ``None``, ``""`` and ``"default"`` (unless a profile
    of that name is defined) mean the defaults.

    Raises UnknownProfileError for any other name that is not defined.  A
    profile exists to hold a device back from settings it must not get;
    quietly applying the defaults in its place does the opposite.
    """
    skipped: set[str] = set()
    extras: list[ExtraCommand] = []

    if profile_name and profile_name not in config.profiles and profile_name != "default":
        raise UnknownProfileError(profile_name, sorted(config.profiles))

    if not profile_name or profile_name not in config.profiles:
        return ResolvedProfile(
            name="default",
            config=config,
            skipped=skipped,
            extra_commands=extras,
        )

    profile = config.profiles[profile_name]
    extras = list(profile.extra_commands)

    # Build a modified copy of the config with profile overrides
    overrides: dict[str, Any] = {}
    for fld in PROFILE_SETTING_FIELDS:
        val = getattr(profile, fld)
        if val is SKIP:
            skipped.add(fld)
        elif val is not None:
            overrides[fld] = val

    # A copy of the config with the overrides applied.  Everything the
    # profile does not name is carried over as it is.
    effective = replace(config, **overrides)

    return ResolvedProfile(
        name=profile_name,
        config=effective,
        skipped=skipped,
        extra_commands=extras,
    )


# host_key_checking values.  "strict" refuses any changed key; "first-boot"
# also accepts a new key from a device in first-boot state (a replaced or
# factory-restored unit on a reused address); "off" checks nothing.
HOST_KEYS_STRICT = "strict"
HOST_KEYS_FIRST_BOOT = "first-boot"
HOST_KEYS_OFF = "off"
HOST_KEY_MODES = (HOST_KEYS_STRICT, HOST_KEYS_FIRST_BOOT, HOST_KEYS_OFF)


def setting_warnings(config: Config) -> list[str]:
    """Things about ``config`` an operator should know before a run.

    Not errors: the settings are well-formed, but what they do on a device
    is not what the setting's name suggests.
    """
    warnings: list[str] = []
    fips = {"defaults": config.fips_mode}
    fips.update({f"profile '{name}'": p.fips_mode for name, p in config.profiles.items()})
    on = [where for where, value in fips.items()
          if isinstance(value, str) and value.upper() == "ON"]
    if on:
        warnings.append(
            "fips_mode is ON in " + ", ".join(on) + ". The device command "
            "reference documents only FIPSMODE OFF and says to use RESTORE to "
            "enable FIPS mode, so the device may reject FIPSMODE ON; a rejected "
            "setting fails the provisioning run."
        )
    for where, cfg in [("defaults", config)] + [
            (f"profile '{name}'", p) for name, p in config.profiles.items()]:
        for fld, what in (("login_attempts", "console"), ("user_login_attempts", "user")):
            if getattr(cfg, fld) == 0:
                warnings.append(
                    f"{fld} is 0 in {where}: the device allows unlimited {what} "
                    "login attempts (no lockout).")
    if config.host_key_checking == HOST_KEYS_OFF:
        warnings.append(
            "host_key_checking is off: passwords are sent to whatever answers "
            "on an address, without checking it is the device seen before.")
    elif config.host_key_checking == HOST_KEYS_FIRST_BOOT:
        warnings.append(
            "host_key_checking is first-boot: anything that presents itself as "
            "a factory-fresh device is given the new administrator password, "
            "even on an address where another device was seen before.")
    return warnings


@dataclass
class CsrDefaults:
    """Default values for CSR generation, reused across devices."""

    country: str = ""
    state: str = ""
    locality: str = ""
    organization: str = ""
    organizational_unit: str = ""
    email: str = ""


@dataclass
class CertificateConfig:
    """Certificate file paths for bulk deployment."""

    cert_file: str = ""           # Path to .pem/.cer/.pfx cert file
    intermediate_file: str = ""   # Path to intermediate CA cert
    root_ca_file: str = ""        # Path to root CA cert


@dataclass
class Config:
    """Application configuration loaded from YAML."""

    timezone: str = "33"
    ntp_server: str = "pool.ntp.org"
    pubkey_file: str = "~/.ssh/id_rsa.pub"
    firmware_dir: str = "~/Downloads"
    web_port: int = 8080
    secure_web_port: int = 8443
    user_login_attempts: int = 5
    user_lockout_time: str = "1m"
    login_attempts: int = 20
    lockout_time: str = "5m"
    fips_mode: str = "OFF"
    last_program_file: str = ""
    last_project_file: str = ""
    firmware_urls: dict[str, FirmwareSource] = field(default_factory=dict)
    firmware_server: str = ""
    # Provisioning leaves firmware alone unless this is on (or the operator
    # says yes when asked).  Installing firmware restarts the device again.
    install_firmware: bool = False
    dns_servers: list[str] = field(default_factory=list)
    discovery_timeout: int = 5
    discovery_broadcast_count: int = 3
    # Per-device time budget (seconds) and concurrency for the first-boot
    # check that runs after discovery.  Defaults mirror FIRST_BOOT_BUDGET /
    # FIRST_BOOT_WORKERS in ssh.py, duplicated here to keep models.py free of
    # heavier imports.
    discovery_probe_timeout: float = 10.0
    discovery_probe_workers: int = 16
    profiles: dict[str, Profile] = field(default_factory=dict)
    csr_defaults: CsrDefaults = field(default_factory=CsrDefaults)
    certificates: CertificateConfig = field(default_factory=CertificateConfig)
    default_username: str = ""
    ssh_key_auth: bool = True
    # What to do when a device shows a different SSH host key from the one
    # recorded for its address: see HOST_KEY_MODES.
    host_key_checking: str = HOST_KEYS_STRICT
