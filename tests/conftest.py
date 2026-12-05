"""Shared test setup."""

from __future__ import annotations

import pytest

from crestron_setup import hostkeys


@pytest.fixture(autouse=True)
def _isolated_host_keys(tmp_path, monkeypatch):
    """Keep every test away from the developer's recorded SSH host keys."""
    monkeypatch.setattr(hostkeys, "known_hosts_path",
                        lambda: tmp_path / "host-keys" / "known_hosts")
    monkeypatch.setattr(hostkeys, "_mode", hostkeys.HOST_KEYS_STRICT)
    monkeypatch.setattr(hostkeys, "_store_problem", None)
