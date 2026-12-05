"""Configuration loading and management."""

from __future__ import annotations

import difflib
import os
import platform
import re
import tempfile
from pathlib import Path

import yaml

from .models import (
    CertificateConfig,
    Config,
    CsrDefaults,
    ExtraCommand,
    FirmwareSource,
    HOST_KEY_MODES,
    Profile,
    SKIP,
)

APP_NAME = "crestron-setup"


def _config_dir() -> Path:
    """Return the platform-appropriate config directory."""
    if platform.system() == "Windows":
        base = os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    return Path.home() / ".config" / APP_NAME


def _config_path() -> Path:
    return _config_dir() / "config.yaml"


class ConfigError(Exception):
    """The config file cannot be used as written.

    ``problems`` lists everything wrong with it.  The tool does not start
    on a config it only half understands: a misspelt key or a value read
    as something else silently becomes a default, and the default is then
    pushed to a processor.
    """

    def __init__(self, path: Path, problems: list[str]):
        self.path = path
        self.problems = problems
        super().__init__(f"{path}: " + "; ".join(problems))


class _ConfigLoader(yaml.SafeLoader):
    """SafeLoader that reads values as an operator would.

    Stock YAML 1.1 turns ``OFF``/``ON``/``yes``/``no`` into booleans and
    ``033`` into the octal number 27.  For this file that meant
    ``fips_mode: OFF`` in a profile was read as "skip this setting" and
    ``timezone: 033`` set timezone 27.  Here only true/false are booleans,
    only plain decimal digits are numbers, and everything else is the text
    that was typed.
    """


_ConfigLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers
            if tag.rsplit(":", 1)[-1] not in ("bool", "int", "float", "timestamp")]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_ConfigLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))
_ConfigLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int",
    re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$"), list("-+0123456789"))
_ConfigLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)$"), list("-+0123456789."))


_TOP_LEVEL_KEYS = (
    "timezone", "ntp_server", "pubkey_file", "firmware_dir", "web_port",
    "secure_web_port", "user_login_attempts", "user_lockout_time",
    "login_attempts", "lockout_time", "fips_mode", "last_program_file",
    "last_project_file", "firmware_urls", "firmware_server",
    "install_firmware", "dns_servers", "discovery", "profiles",
    "csr_defaults", "certificates", "default_username", "ssh_key_auth",
    "host_key_checking",
)
_PROFILE_SETTINGS = (
    "timezone", "ntp_server", "pubkey_file", "web_port", "secure_web_port",
    "user_login_attempts", "user_lockout_time", "login_attempts",
    "lockout_time", "fips_mode",
)
_PROFILE_KEYS = ("models", "extra_commands") + _PROFILE_SETTINGS
_PORT_FIELDS = ("web_port", "secure_web_port")
_ATTEMPT_FIELDS = ("user_login_attempts", "login_attempts")
_LOCKOUT_FIELDS = ("user_lockout_time", "lockout_time")
_SECTION_KEYS = {
    "discovery": ("timeout", "broadcast_count", "probe_timeout", "probe_workers"),
    "csr_defaults": ("country", "state", "locality", "organization",
                     "organizational_unit", "email"),
    "certificates": ("cert_file", "intermediate_file", "root_ca_file"),
}

_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_LOCKOUT_RE = re.compile(r"^(?:-1|[0-9]+[hmHM]?)$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _unknown_keys(found, known, where: str) -> list[str]:
    problems = []
    for key in found:
        if key in known:
            continue
        close = difflib.get_close_matches(str(key), known, n=1)
        hint = f" — did you mean '{close[0]}'?" if close else ""
        problems.append(f"{where}: unknown setting '{key}'{hint}")
    return problems


def setting_problem(field: str, value: object) -> str | None:
    """Why ``value`` cannot be used for the setting ``field``, or None.

    Every one of these values becomes part of a console command, so each
    must be a single well-formed word of the right kind.
    """
    if field in _PORT_FIELDS:
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{field} must be a whole number, not {value!r}"
        if not 1 <= value <= 65535:
            return f"{field} must be between 1 and 65535, not {value}"
        return None
    if field in _ATTEMPT_FIELDS:
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{field} must be a whole number, not {value!r}"
        if value < -1:
            return f"{field} must be 0 or more (or -1 for the device default)"
        return None
    if not isinstance(value, str):
        return f"{field} must be text, not {value!r} — put it in quotes"
    if field == "timezone":
        if not re.fullmatch(r"[0-9]{1,3}", value):
            return f"timezone must be a timezone number such as 33, not '{value}'"
    elif field == "ntp_server":
        if not _HOST_RE.match(value):
            return f"ntp_server must be a host name or address, not '{value}'"
    elif field in _LOCKOUT_FIELDS:
        if not _LOCKOUT_RE.match(value):
            return (f"{field} must be a number of minutes or hours such as "
                    f"5m or 1h, not '{value}'")
    elif field == "fips_mode":
        if value.upper() not in ("ON", "OFF"):
            return f"fips_mode must be ON or OFF, not '{value}'"
    elif field == "pubkey_file":
        if not value or _CONTROL_RE.search(value):
            return "pubkey_file must be a file path or URL"
    elif field == "host_key_checking":
        if value.lower() not in HOST_KEY_MODES:
            return ("host_key_checking must be one of "
                    + ", ".join(HOST_KEY_MODES) + f", not '{value}'")
    return None


def _coerce(field: str, value: object) -> object:
    """Bring a loaded value to the type its setting uses, where that is safe."""
    if field in _PORT_FIELDS + _ATTEMPT_FIELDS:
        if isinstance(value, str) and re.fullmatch(r"[-+]?[0-9]+", value.strip()):
            return int(value.strip())
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # timezone: 33, lockout_time: 0 — a bare number where text is used.
        return str(value)
    if isinstance(value, str) and field == "fips_mode":
        return value.upper()
    return value


def _parse_firmware_urls(raw: dict | None) -> dict[str, FirmwareSource]:
    """Parse firmware_urls section from YAML into FirmwareSource objects."""
    if not raw:
        return {}
    result: dict[str, FirmwareSource] = {}
    for model, value in raw.items():
        if isinstance(value, str):
            result[model.upper()] = FirmwareSource(url=value)
        elif isinstance(value, dict):
            result[model.upper()] = FirmwareSource(
                url=value.get("url", ""),
                headers=value.get("headers", {}),
            )
    return result


def _parse_profiles(raw: object, problems: list[str] | None = None) -> dict[str, Profile]:
    """Parse profiles section from YAML into Profile objects.

    Anything that cannot be understood is appended to ``problems``.
    """
    if problems is None:
        problems = []
    if not raw:
        return {}
    if not isinstance(raw, dict):
        problems.append("profiles: must be a mapping of profile name to settings")
        return {}
    result: dict[str, Profile] = {}

    for name, pdata in raw.items():
        where = f"profile '{name}'"
        if not isinstance(name, str) or not name.strip():
            problems.append(f"profiles: '{name}' is not a usable profile name")
            continue
        if pdata is None:
            pdata = {}
        if not isinstance(pdata, dict):
            problems.append(f"{where}: must be a mapping of settings")
            continue
        problems.extend(_unknown_keys(pdata, _PROFILE_KEYS, where))
        kwargs: dict = {}

        # Model patterns
        models = pdata.get("models") or []
        if isinstance(models, str):
            models = [models]
        if not isinstance(models, list) or not all(isinstance(m, str) for m in models):
            problems.append(f"{where}: models must be a list of model patterns")
            models = []
        kwargs["models"] = models

        # Extra commands
        raw_cmds = pdata.get("extra_commands") or []
        if not isinstance(raw_cmds, list):
            problems.append(f"{where}: extra_commands must be a list")
            raw_cmds = []
        extras: list[ExtraCommand] = []
        for cmd in raw_cmds:
            if isinstance(cmd, str):
                extra = ExtraCommand(command=cmd)
            elif isinstance(cmd, dict) and isinstance(cmd.get("command"), str):
                extra = ExtraCommand(command=cmd["command"],
                                     label=str(cmd.get("label") or ""))
            else:
                problems.append(f"{where}: extra command {cmd!r} must be text, "
                                "or a mapping with a 'command'")
                continue
            if not extra.command.strip() or _CONTROL_RE.search(extra.command):
                problems.append(f"{where}: extra command {extra.command!r} must be "
                                "one non-empty line")
                continue
            extras.append(extra)
        kwargs["extra_commands"] = extras

        # Setting overrides.  Only a real ``false`` means "skip".
        for fld in _PROFILE_SETTINGS:
            if fld not in pdata or pdata[fld] is None:
                continue
            val = pdata[fld]
            if val is False:
                kwargs[fld] = SKIP
                continue
            if val is True:
                problems.append(f"{where}: {fld} cannot be 'true' — give a value, "
                                "or false to skip the setting")
                continue
            val = _coerce(fld, val)
            problem = setting_problem(fld, val)
            if problem:
                problems.append(f"{where}: {problem}")
                continue
            kwargs[fld] = val

        result[name] = Profile(**kwargs)
    return result


def _serialize_profiles(profiles: dict[str, Profile]) -> dict:
    """Serialize profiles back to YAML-compatible dicts."""
    result: dict = {}
    setting_fields = {
        "timezone", "ntp_server", "pubkey_file", "web_port",
        "secure_web_port", "user_login_attempts", "user_lockout_time",
        "login_attempts", "lockout_time", "fips_mode",
    }
    for name, profile in profiles.items():
        pdata: dict = {}
        if profile.models:
            pdata["models"] = profile.models
        # Setting overrides
        for fld in setting_fields:
            val = getattr(profile, fld)
            if val is SKIP:
                pdata[fld] = False
            elif val is not None:
                pdata[fld] = val
        # Extra commands
        if profile.extra_commands:
            pdata["extra_commands"] = [
                {"command": ec.command, "label": ec.label}
                if ec.label else ec.command
                for ec in profile.extra_commands
            ]
        result[name] = pdata
    return result


def _parse_dns_servers(raw: object) -> list[str]:
    """Parse the dns_servers key, accepting a list or a comma-separated string."""
    if not raw:
        return []
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        return []
    return [p.strip() for p in parts if str(p).strip()]


def _section(data: dict, key: str, problems: list[str]) -> dict:
    """A nested mapping from the config, checked for unknown keys."""
    raw = data.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{key}: must be a mapping")
        return {}
    problems.extend(_unknown_keys(raw, _SECTION_KEYS[key], key))
    return raw


def _number(raw: dict, key: str, default, kind, minimum, where: str,
            problems: list[str]):
    """A numeric option with a floor; a bad value is a problem, not a crash."""
    value = raw.get(key, default)
    if isinstance(value, str):
        try:
            value = kind(value.strip())
        except ValueError:
            pass
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{where}{key} must be a number, not {value!r}")
        return default
    return max(minimum, kind(value))


def _text(raw: dict, key: str, default: str, where: str, problems: list[str]) -> str:
    value = raw.get(key, default)
    if value is None:
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str) or _CONTROL_RE.search(value):
        problems.append(f"{where}{key} must be text, not {value!r}")
        return default
    return value


def _flag(raw: dict, key: str, default: bool, problems: list[str]) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        problems.append(f"{key} must be true or false, not {value!r}")
        return default
    return value


def find_config_path() -> Path:
    """The config file that load_config() reads: local first, then per-user."""
    local = Path("config.yaml")
    return local if local.exists() else _config_path()


def load_config() -> Config:
    """Load config from YAML, falling back to defaults for missing keys.

    Raises ConfigError, listing every problem, if the file cannot be read
    as written.  A missing file is not an error: the defaults apply.
    """
    path = find_config_path()

    data: object = {}
    if path.exists():
        try:
            with open(path, encoding="utf-8-sig") as f:
                data = yaml.load(f, Loader=_ConfigLoader) or {}  # noqa: S506 - SafeLoader subclass
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f" (line {mark.line + 1})" if mark else ""
            raise ConfigError(path, [f"Not valid YAML{where}"]) from exc
        except (OSError, UnicodeError) as exc:
            raise ConfigError(path, [f"Cannot be read: {exc}"]) from exc
    if not isinstance(data, dict):
        raise ConfigError(path, ["The file must be a mapping of setting names to values"])

    problems: list[str] = _unknown_keys(data, _TOP_LEVEL_KEYS, "config")
    defaults = Config()

    settings: dict[str, object] = {}
    for fld in _PROFILE_SETTINGS:
        value = _coerce(fld, data.get(fld, getattr(defaults, fld)))
        if value is None:
            value = getattr(defaults, fld)
        problem = setting_problem(fld, value)
        if problem:
            problems.append(problem)
            value = getattr(defaults, fld)
        settings[fld] = value
    if settings["web_port"] == settings["secure_web_port"]:
        problems.append("web_port and secure_web_port must be different")

    discovery = _section(data, "discovery", problems)
    csr_raw = _section(data, "csr_defaults", problems)
    cert_raw = _section(data, "certificates", problems)

    csr_defaults = CsrDefaults(**{
        key: _text(csr_raw, key, "", "csr_defaults.", problems)
        for key in _SECTION_KEYS["csr_defaults"]
    })
    certificates = CertificateConfig(**{
        key: _text(cert_raw, key, "", "certificates.", problems)
        for key in _SECTION_KEYS["certificates"]
    })

    host_keys = data.get("host_key_checking")
    if host_keys is None:
        host_keys = defaults.host_key_checking
    problem = setting_problem("host_key_checking", host_keys)
    if problem:
        problems.append(problem)
        host_keys = defaults.host_key_checking
    host_keys = host_keys.lower()

    firmware_urls = data.get("firmware_urls")
    if firmware_urls is not None and not isinstance(firmware_urls, dict):
        problems.append("firmware_urls must be a mapping of model to URL")
        firmware_urls = None

    config = Config(
        firmware_dir=_text(data, "firmware_dir", "~/Downloads", "", problems),
        last_program_file=_text(data, "last_program_file", "", "", problems),
        last_project_file=_text(data, "last_project_file", "", "", problems),
        firmware_urls=_parse_firmware_urls(firmware_urls),
        firmware_server=_text(data, "firmware_server", "", "", problems),
        install_firmware=_flag(data, "install_firmware", False, problems),
        dns_servers=_parse_dns_servers(data.get("dns_servers")),
        discovery_timeout=_number(discovery, "timeout", 5, int, 1,
                                  "discovery.", problems),
        discovery_broadcast_count=_number(discovery, "broadcast_count", 3, int, 1,
                                          "discovery.", problems),
        discovery_probe_timeout=_number(discovery, "probe_timeout", 10.0, float, 2.0,
                                        "discovery.", problems),
        discovery_probe_workers=_number(discovery, "probe_workers", 16, int, 1,
                                        "discovery.", problems),
        profiles=_parse_profiles(data.get("profiles"), problems),
        csr_defaults=csr_defaults,
        certificates=certificates,
        default_username=_text(data, "default_username", "", "", problems),
        ssh_key_auth=_flag(data, "ssh_key_auth", True, problems),
        host_key_checking=host_keys,
        **settings,  # type: ignore[arg-type]
    )
    if problems:
        raise ConfigError(path, problems)
    return config


def save_config(config: Config) -> Path:
    """Save current config to the platform config directory."""
    path = _config_path()
    make_private_dir(path.parent)

    # Build firmware_urls for YAML
    fw_urls: dict = {}
    for model, src in config.firmware_urls.items():
        if src.headers:
            fw_urls[model] = {"url": src.url, "headers": src.headers}
        else:
            fw_urls[model] = src.url

    data: dict = {
        "timezone": config.timezone,
        "ntp_server": config.ntp_server,
        "pubkey_file": config.pubkey_file,
        "firmware_dir": config.firmware_dir,
        "web_port": config.web_port,
        "secure_web_port": config.secure_web_port,
        "user_login_attempts": config.user_login_attempts,
        "user_lockout_time": config.user_lockout_time,
        "login_attempts": config.login_attempts,
        "lockout_time": config.lockout_time,
        "fips_mode": config.fips_mode,
        "last_program_file": config.last_program_file,
        "last_project_file": config.last_project_file,
        "firmware_urls": fw_urls,
        "discovery": {
            "timeout": config.discovery_timeout,
            "broadcast_count": config.discovery_broadcast_count,
            "probe_timeout": config.discovery_probe_timeout,
            "probe_workers": config.discovery_probe_workers,
        },
    }

    if config.firmware_server:
        data["firmware_server"] = config.firmware_server
    data["install_firmware"] = config.install_firmware

    if config.dns_servers:
        data["dns_servers"] = list(config.dns_servers)

    if config.default_username:
        data["default_username"] = config.default_username
    data["ssh_key_auth"] = config.ssh_key_auth
    data["host_key_checking"] = config.host_key_checking

    if config.profiles:
        data["profiles"] = _serialize_profiles(config.profiles)

    # CSR defaults
    csr = config.csr_defaults
    if any([csr.country, csr.state, csr.locality, csr.organization,
            csr.organizational_unit, csr.email]):
        data["csr_defaults"] = {
            k: v for k, v in {
                "country": csr.country,
                "state": csr.state,
                "locality": csr.locality,
                "organization": csr.organization,
                "organizational_unit": csr.organizational_unit,
                "email": csr.email,
            }.items() if v
        }

    # Certificate paths
    cert = config.certificates
    if any([cert.cert_file, cert.intermediate_file, cert.root_ca_file]):
        data["certificates"] = {
            k: v for k, v in {
                "cert_file": cert.cert_file,
                "intermediate_file": cert.intermediate_file,
                "root_ca_file": cert.root_ca_file,
            }.items() if v
        }

    _write_private(path, yaml.dump(data, default_flow_style=False, sort_keys=False))
    return path


def hand_back(path: Path) -> None:
    """Under sudo, give a file this tool wrote back to the home's owner.

    Discovery is often run with sudo, and on macOS sudo keeps HOME, so the
    config folder is still the operator's own.  A file left there owned by
    root and readable only by root would stop the tool starting the next
    time it is run without sudo.  Does nothing unless the file is inside a
    home directory that belongs to someone other than the current user.
    """
    if os.name != "posix":
        return
    try:
        home = Path.home().resolve()
        owner = home.stat()
        if owner.st_uid == os.geteuid():
            return
        if home not in path.resolve().parents:
            return
        os.chown(path, owner.st_uid, owner.st_gid)
    except (OSError, RuntimeError):
        pass


def make_private_dir(path: Path) -> None:
    """Create ``path`` (0700) and hand any folder this made to the home's owner."""
    missing = []
    probe = path
    while not probe.exists() and probe != probe.parent:
        missing.append(probe)
        probe = probe.parent
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    for made in missing:
        hand_back(made)


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` whole, readable only by its owner.

    The config can hold firmware-server tokens (``firmware_urls`` headers),
    so it is not left readable by other accounts on the computer, and a
    crash part-way cannot leave half a file for the next start to refuse.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        hand_back(Path(tmp))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
