"""SSH host keys this tool has seen.

The tool sends administrator passwords to whatever answers on an address,
so it has to know that the thing answering is the device it met before.
The first time a host is contacted its key is recorded ("trust on first
use"); after that a different key is refused before any login is tried.

The keys live in a ``known_hosts`` file of the tool's own, beside the config
file.  The operator's ``~/.ssh/known_hosts`` is neither read nor written.
"""

from __future__ import annotations

import base64
import hashlib
import os
import tempfile
import threading
from pathlib import Path

import paramiko

from .config import _config_dir, hand_back, make_private_dir
from .models import HOST_KEYS_FIRST_BOOT, HOST_KEYS_OFF, HOST_KEYS_STRICT

# How much a connection trusts the key it is shown.
TRUST_KNOWN = "known"      # must match the recorded key; a new host is recorded
TRUST_REPLACE = "replace"  # whatever answers is recorded, replacing an old key
TRUST_ANY = "any"          # nothing is checked and nothing is recorded

_lock = threading.Lock()
_mode = HOST_KEYS_STRICT
_store_problem: str | None = None


def configure(mode: str) -> None:
    """Set the checking mode for this process (``host_key_checking``)."""
    global _mode
    _mode = mode if mode in (HOST_KEYS_STRICT, HOST_KEYS_FIRST_BOOT,
                             HOST_KEYS_OFF) else HOST_KEYS_STRICT


def mode() -> str:
    return _mode


def trust_for(first_boot: bool = False, probe: bool = False) -> str:
    """Which trust level a connection gets under the current mode.

    ``probe`` is a connection that sends nothing worth protecting (the
    first-boot check).  ``first_boot`` is the connection that creates the
    first account on a device already identified as factory-fresh.
    """
    if probe or _mode == HOST_KEYS_OFF:
        return TRUST_ANY
    if first_boot and _mode == HOST_KEYS_FIRST_BOOT:
        return TRUST_REPLACE
    return TRUST_KNOWN


def known_hosts_path() -> Path:
    return _config_dir() / "known_hosts"


def store_problem() -> str | None:
    """Why keys are not being recorded, if recording has failed."""
    return _store_problem


def fingerprint(key: paramiko.PKey) -> str:
    """The key's fingerprint as OpenSSH prints it (``SHA256:…``)."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def _load() -> paramiko.HostKeys:
    keys = paramiko.HostKeys()
    try:
        keys.load(str(known_hosts_path()))
    except FileNotFoundError:
        pass
    return keys


def _unreadable(exc: OSError) -> str:
    return (f"SSH host keys cannot be read from {known_hosts_path()} "
            f"({exc.strerror or exc}); devices are not being checked against "
            "the keys recorded for them")


def _save(keys: paramiko.HostKeys) -> None:
    """Write the file whole, readable only by its owner."""
    path = known_hosts_path()
    make_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".known_hosts-")
    os.close(fd)  # mkstemp creates it 0600; HostKeys.save reopens by name
    try:
        keys.save(tmp)
        hand_back(Path(tmp))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _without(keys: paramiko.HostKeys, host: str) -> paramiko.HostKeys:
    kept = paramiko.HostKeys()
    for name in keys.keys():
        if name == host:
            continue
        for keytype, key in keys[name].items():
            kept.add(name, keytype, key)
    return kept


def remember(host: str, key: paramiko.PKey, replace: bool = False) -> bool:
    """Record ``key`` for ``host``.  True if it took the place of another.

    Without ``replace`` a host that already has a different key raises
    ``paramiko.BadHostKeyException`` — two connections can meet a new host
    at the same moment, and the second must not overwrite the first.
    """
    global _store_problem
    with _lock:
        try:
            keys = _load()
        except OSError as exc:
            _store_problem = _unreadable(exc)
            return False
        recorded = keys.lookup(host) or {}
        same = recorded.get(key.get_name())
        if same is not None and same == key:
            return False
        if recorded and not replace:
            expected = same if same is not None else next(iter(recorded.values()))
            raise paramiko.BadHostKeyException(host, key, expected)
        if recorded:
            keys = _without(keys, host)
        keys.add(host, key.get_name(), key)
        try:
            _save(keys)
            _store_problem = None
        except OSError as exc:
            # The connection carries on: refusing every new device because
            # a folder is read-only would stop the tool working at all.
            _store_problem = (
                f"SSH host keys cannot be saved to {known_hosts_path()} "
                f"({exc.strerror or exc}); new devices are not being remembered")
        return bool(recorded)


def forget(host: str) -> bool:
    """Drop the recorded key for ``host``.  True if there was one."""
    with _lock:
        try:
            keys = _load()
        except OSError:
            return False
        if keys.lookup(host) is None:
            return False
        try:
            _save(_without(keys, host))
        except OSError:
            return False
        return True


def forget_all() -> int:
    """Drop every recorded key.  Returns how many hosts were forgotten."""
    with _lock:
        try:
            count = len(_load().keys())
            if count:
                _save(paramiko.HostKeys())
        except OSError:
            return 0
        return count


def known() -> list[tuple[str, str, str]]:
    """Every recorded key as (host, key type, fingerprint), sorted by host."""
    with _lock:
        try:
            keys = _load()
        except OSError:
            return []
    rows = []
    for host in keys.keys():
        for keytype, key in keys[host].items():
            rows.append((host, keytype, fingerprint(key)))
    return sorted(rows)


class _Remember(paramiko.MissingHostKeyPolicy):
    """Record the key of a host paramiko found no entry for."""

    def __init__(self, replace: bool = False):
        self.replace = replace
        self.replaced = False

    def missing_host_key(self, client, hostname, key) -> None:
        self.replaced = remember(hostname, key, replace=self.replace)


class _Accept(paramiko.MissingHostKeyPolicy):
    """Accept any key and record nothing."""

    def missing_host_key(self, client, hostname, key) -> None:
        return


def prepare(client: paramiko.SSHClient, trust: str = TRUST_KNOWN):
    """Give ``client`` the host-key behaviour for ``trust``.

    Returns the policy installed, whose ``replaced`` attribute (when it has
    one) says afterwards whether an older key was overwritten.
    """
    if trust == TRUST_ANY:
        policy: paramiko.MissingHostKeyPolicy = _Accept()
    elif trust == TRUST_REPLACE:
        # No recorded keys are loaded, so every key is "missing" and the
        # policy decides.
        policy = _Remember(replace=True)
    else:
        policy = _Remember()
        # With the recorded keys loaded paramiko asks the device for the
        # key type it showed before, and refuses a different key itself.
        global _store_problem
        with _lock:
            try:
                recorded = _load()
            except OSError as exc:
                _store_problem = _unreadable(exc)
                recorded = paramiko.HostKeys()
        store = client.get_host_keys()
        for host in recorded.keys():
            for keytype, key in recorded[host].items():
                store.add(host, keytype, key)
    client.set_missing_host_key_policy(policy)
    return policy
