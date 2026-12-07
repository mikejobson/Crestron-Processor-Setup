"""The Download Firmware menu and the sources it draws on.

A firmware server can serve any model, so the menu must not insist on a
per-model URL.  No device, no network.
"""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from crestron_setup import cli, firmware
from crestron_setup.firmware import (
    FirmwareServerInfo,
    download_firmware,
    has_download_source,
    model_name_problem,
)
from crestron_setup.models import Config, FirmwareSource

SERVER = "https://fw.test/api"


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


@pytest.fixture
def menu(monkeypatch):
    """Run _flow_firmware with scripted answers; report what it did."""

    def _run(config, answers, local=None):
        out = io.StringIO()
        asked: list[str] = []
        downloads: list[str] = []
        queue = list(answers)

        def take(kind):
            def prompt(*a, **k):
                asked.append(kind)
                if "choices" in k:
                    _run.choices = list(k["choices"])
                assert queue, f"asked for more input than scripted ({kind})"
                return _Answer(queue.pop(0))
            return prompt

        for kind in ("select", "text", "confirm"):
            monkeypatch.setattr(cli.questionary, kind, take(kind))
        monkeypatch.setattr(cli, "console", Console(file=out, width=200))
        monkeypatch.setattr(cli, "_header", lambda *a, **k: None)
        monkeypatch.setattr(cli, "_pause", lambda *a, **k: None)
        monkeypatch.setattr(cli, "find_local_firmware",
                            lambda model, config: local or (None, ""))
        monkeypatch.setattr(cli, "download_firmware",
                            lambda model, config, console: downloads.append(model))
        cli._flow_firmware(config)
        assert not queue, f"scripted answers were not all used: {queue}"
        return downloads, asked, out.getvalue()

    return _run


def test_a_firmware_server_alone_is_enough_to_download(menu):
    # Reported from a real config: a server set, no per-model URLs, and the
    # menu said "No firmware URLs configured".
    downloads, asked, out = menu(Config(firmware_server=SERVER), ["mc4"])

    assert downloads == ["MC4"]
    assert asked == ["text"]
    assert "No firmware" not in out


def test_nothing_configured_says_how_to_configure_either_source(menu):
    downloads, asked, out = menu(Config(), [])

    assert downloads == [] and asked == []
    assert "No firmware source configured" in out
    assert "Firmware Server URL" in out and "firmware_urls" in out


def test_urls_alone_offer_only_the_models_that_have_one(menu):
    config = Config(firmware_urls={"CP4": FirmwareSource(url="https://x.test/cp4.puf")})

    downloads, asked, _out = menu(config, ["CP4"])

    assert menu.choices == ["CP4", "Cancel"]
    assert downloads == ["CP4"] and asked == ["select"]


def test_with_both_sources_another_model_can_be_typed(menu):
    config = Config(firmware_server=SERVER,
                    firmware_urls={"CP4": FirmwareSource(url="https://x.test/cp4.puf")})

    downloads, asked, _out = menu(config, [cli._OTHER_MODEL, "rmc4"])

    assert downloads == ["RMC4"]
    assert asked == ["select", "text"]


def test_with_both_sources_a_listed_model_needs_no_typing(menu):
    config = Config(firmware_server=SERVER,
                    firmware_urls={"CP4": FirmwareSource(url="https://x.test/cp4.puf")})

    downloads, asked, _out = menu(config, ["CP4"])

    assert downloads == ["CP4"] and asked == ["select"]


@pytest.mark.parametrize("answers", [[None], [""], ["../etc"]])
def test_backing_out_or_a_bad_name_downloads_nothing(menu, answers):
    downloads, _asked, _out = menu(Config(firmware_server=SERVER), answers)

    assert downloads == []


def test_cancel_in_the_list_downloads_nothing(menu):
    config = Config(firmware_urls={"CP4": FirmwareSource(url="https://x.test/cp4.puf")})

    downloads, _asked, _out = menu(config, ["Cancel"])

    assert downloads == []


def test_a_package_already_on_disk_is_not_fetched_again_unasked(menu, tmp_path):
    local = (tmp_path / "mc4_2.8006.00322.01.puf", "2.8006.00322.01")

    downloads, asked, out = menu(Config(firmware_server=SERVER), ["MC4", False], local=local)

    assert downloads == [] and asked == ["text", "confirm"]
    assert "Local firmware found" in out


# ── the pieces ────────────────────────────────────────────────────────── #


@pytest.mark.parametrize("name", ["CP4", "mc4", "MC4-R", "DIN-AP4", " CP4 "])
def test_real_model_names_are_accepted(name):
    assert model_name_problem(name) is None


@pytest.mark.parametrize("name", ["", "  ", "CP4/../x", "CP 4", "CP4?x=1", "-CP4", "a" * 41,
                                  "CP4\nMC4", "CP4.json"])
def test_a_name_that_would_change_the_url_is_refused(name):
    assert model_name_problem(name)


def test_a_server_is_a_source_for_every_model():
    assert has_download_source("ANYTHING", Config(firmware_server=SERVER))


def test_without_a_server_only_models_with_a_url_have_a_source():
    config = Config(firmware_urls={"CP4": FirmwareSource(url="https://x.test/cp4.puf"),
                                   "MC4": FirmwareSource(url="")})

    assert has_download_source("cp4", config)
    assert not has_download_source("MC4", config)
    assert not has_download_source("RMC4", config)


def _console():
    out = io.StringIO()
    return Console(file=out, width=200), out


def test_a_server_with_nothing_for_the_model_says_so(monkeypatch):
    # It used to return without printing anything at all.
    monkeypatch.setattr(firmware, "query_firmware_server", lambda model, url: None)
    console, out = _console()

    assert download_firmware("ZZ9", Config(firmware_server=SERVER), console) is None
    assert "no firmware for ZZ9" in out.getvalue()


def test_a_failed_server_download_is_not_also_reported_as_missing(monkeypatch):
    info = FirmwareServerInfo(version="1.0", filename="zz9.puf", file_hash="",
                              file_size=1, download_url="https://fw.test/zz9.puf",
                              compatible_models=[])
    monkeypatch.setattr(firmware, "query_firmware_server", lambda model, url: info)
    monkeypatch.setattr(firmware, "download_from_server",
                        lambda info, console=None: (None, "boom"))
    console, out = _console()

    assert download_firmware("ZZ9", Config(firmware_server=SERVER), console) is None
    assert "Server download failed" in out.getvalue()
    assert "no firmware for" not in out.getvalue()
