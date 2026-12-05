"""Loading and validating batch files (CSV or YAML).

A batch file decides which processors are logged into and, on a factory-fresh
one, what its admin password becomes.  So nothing here guesses: a value that
is not exactly what was written is an error, every problem in the file is
reported together, and the caller gets entries only when there are none.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import yaml

HOST_KEYS = ("hostname", "ip", "host")
KNOWN_KEYS = (*HOST_KEYS, "username", "password", "profile")

# "default" has always meant "no profile" in the example files.
_DEFAULT_PROFILE = "default"


@dataclass(frozen=True)
class BatchEntry:
    """One device from a batch file.

    ``username`` and ``password`` are either both set or both empty; an entry
    without them uses the credentials prompted at runtime.
    """

    row: int
    host: str
    username: str = ""
    password: str = ""
    profile: str | None = None

    @property
    def has_credentials(self) -> bool:
        return bool(self.username)


class BatchFileError(Exception):
    """A batch file could not be used.  ``problems`` lists every reason."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def load_batch(path: Path | str, known_profiles: Iterable[str] = ()) -> list[BatchEntry]:
    """Read ``path`` and return its devices, or raise BatchFileError.

    ``known_profiles`` are the profile names defined in the config; a row
    naming any other profile is an error rather than a silent fall back to
    the defaults.
    """
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".yaml", ".yml"):
        rows = _read_yaml(path)
    elif ext == ".csv":
        rows = _read_csv(path)
    else:
        raise BatchFileError(
            [f"Unsupported file type '{ext}' — use .csv, .yaml or .yml"])

    if not rows:
        raise BatchFileError(["No devices found in the file"])

    profiles = set(known_profiles)
    problems: list[str] = []
    entries: list[BatchEntry] = []
    seen: dict[str, int] = {}

    for number, raw in rows:
        entry, row_problems = _validate_row(number, raw, profiles)
        problems.extend(row_problems)
        if entry is None:
            continue
        key = entry.host.lower()
        if key in seen:
            problems.append(
                f"Row {number}: '{entry.host}' is already listed on row {seen[key]}")
            continue
        seen[key] = number
        entries.append(entry)

    if problems:
        raise BatchFileError(problems)
    return entries


# --------------------------------------------------------------------------- #
#  Readers — return (row number, {key: raw value}) with no interpretation
# --------------------------------------------------------------------------- #


def _read_csv(path: Path) -> list[tuple[int, dict[str, object]]]:
    # utf-8-sig: Excel writes a byte-order mark that would otherwise become
    # part of the first column name and hide every hostname.
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise BatchFileError(["The file is empty"])
        rows: list[tuple[int, dict[str, object]]] = []
        for number, row in enumerate(reader, start=2):  # row 1 is the header
            if None in row:
                raise BatchFileError(
                    [f"Row {number}: more cells than the header has columns"])
            # A short row leaves the missing cells as None — treat as blank.
            rows.append((number, {str(k): (v if v is not None else "")
                                  for k, v in row.items()}))
        return rows


def _read_yaml(path: Path) -> list[tuple[int, dict[str, object]]]:
    with open(path, encoding="utf-8") as f:
        try:
            data = yaml.safe_load(f)
        except yaml.YAMLError as exc:
            raise BatchFileError([f"Not valid YAML: {exc}"]) from None
    if not isinstance(data, dict) or "devices" not in data:
        raise BatchFileError(["YAML must have a top-level 'devices' list"])
    devices = data["devices"]
    if not isinstance(devices, list):
        raise BatchFileError(["'devices' must be a list"])

    rows: list[tuple[int, dict[str, object]]] = []
    for number, item in enumerate(devices, start=1):
        if isinstance(item, str):
            rows.append((number, {"hostname": item}))
        elif isinstance(item, dict):
            rows.append((number, {str(k): v for k, v in item.items()}))
        else:
            raise BatchFileError(
                [f"Device {number}: expected a hostname or a mapping, "
                 f"got {type(item).__name__}"])
    return rows


# --------------------------------------------------------------------------- #
#  Validation
# --------------------------------------------------------------------------- #


def _validate_row(
    number: int, raw: dict[str, object], profiles: set[str],
) -> tuple[BatchEntry | None, list[str]]:
    problems: list[str] = []
    where = f"Row {number}"

    fields: dict[str, str] = {}
    for key, value in raw.items():
        name = key.strip().lower()
        if name not in KNOWN_KEYS:
            problems.append(
                f"{where}: unknown column '{key.strip()}' "
                f"(expected {', '.join(KNOWN_KEYS)})")
            continue
        text = _as_text(value)
        if text is None:
            # YAML turned it into a number, a boolean or something else.
            # 0123456 would arrive as 42798 and `yes` as True — and on a
            # first-boot processor that becomes the admin password.
            problems.append(
                f"{where}: '{name}' must be text — put it in quotes "
                f"(it was read as {type(value).__name__} {value!r})")
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in text):
            problems.append(f"{where}: '{name}' contains a control character")
            continue
        # Passwords are used exactly as written; everything else is trimmed.
        fields[name] = text if name == "password" else text.strip()

    if problems:
        return None, problems

    hosts = [fields[k] for k in HOST_KEYS if fields.get(k)]
    if not hosts:
        return None, [f"{where}: no hostname or IP address"]
    if len(set(hosts)) > 1:
        return None, [f"{where}: more than one of {', '.join(HOST_KEYS)} is set"]
    host = hosts[0]
    if any(c.isspace() for c in host):
        problems.append(f"{where}: hostname '{host}' contains a space")

    username = fields.get("username", "")
    password = fields.get("password", "")
    if any(c.isspace() for c in username):
        problems.append(f"{where}: username contains a space")
    if username and not password:
        problems.append(
            f"{where}: username without a password — give both, or leave "
            "both blank to use the shared credentials")
    elif password and not username:
        problems.append(
            f"{where}: password without a username — give both, or leave "
            "both blank to use the shared credentials")

    profile: str | None = fields.get("profile") or None
    if profile == _DEFAULT_PROFILE and profile not in profiles:
        profile = None
    if profile is not None and profile not in profiles:
        defined = ", ".join(sorted(profiles)) or "none are defined"
        problems.append(
            f"{where}: profile '{profile}' is not in your config ({defined})")

    if problems:
        return None, problems
    return BatchEntry(number, host, username, password, profile), []


def _as_text(value: object) -> str | None:
    """Return ``value`` as text, or None if it is not text to begin with."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return None
