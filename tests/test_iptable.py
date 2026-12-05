"""Tests for IP table management.  IP IDs are hexadecimal."""

from __future__ import annotations

import pytest

from crestron_setup import cli

PIPE_TABLE = """\
IP Table:

CIP_ID|Type  |Status   |DevID|Port |IP Address/SiteName|Model |Description|RoomId
------|------|---------|-----|-----|-------------------|------|-----------|------
    04|Gway  |ONLINE   |   00|41794|10.0.0.20          |TSW-770|Panel [A] |
    0A|Gway  |OFFLINE  |   00|41794|panel-b(10.0.0.21) |      |           |
    10|Peer  |ONLINE   |   00|41794|10.0.0.30          |      |           |
    1B|Gway  |ONLINE   |   00|41794|10.0.0.40          |      |           |
"""

SPACE_TABLE = """\
IP Table:

CIP_ID  Type   Status     DevID  Port   IP Address/SiteName     RoomID
    04  Gway    ONLINE        00  41794  10.0.0.20               (null)
    0A  Gway    OFFLINE       00  41794  10.0.0.21               (null)
    FE  Gway    ONLINE        00  41794  10.0.0.22               ROOM1
"""


@pytest.mark.parametrize("text, expected", [
    ("04", "04"), ("4", "04"), ("0A", "0A"), ("a", "0A"), ("10", "10"),
    ("0x1b", "1B"), ("FE", "FE"),
    ("", None), ("G1", None), ("100", None), ("1 0", None), ("-1", None),
])
def test_ip_ids_are_read_as_hex(text, expected):
    assert cli._cip_id(text) == expected


def test_entries_with_letters_in_the_id_are_not_dropped():
    entries = cli._parse_ipt_output(PIPE_TABLE)
    assert [e.cip_id for e in entries] == ["04", "0A", "10", "1B"]
    assert entries[1].address == "panel-b(10.0.0.21)"


def test_the_whitespace_layout_keeps_hex_ids_too():
    entries = cli._parse_ipt_output(SPACE_TABLE)
    assert [e.cip_id for e in entries] == ["04", "0A", "FE"]
    assert entries[2].room_id == "ROOM1" and entries[0].room_id == ""


def test_the_table_renders_device_text_that_looks_like_markup():
    entries = cli._parse_ipt_output(PIPE_TABLE)
    entries[0].description = "[/bold] oops [red]"
    cli._display_ip_table(entries)   # must not raise MarkupError


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


class Console:
    def __init__(self, replies=None):
        self.replies = replies or {}
        self.sent: list[str] = []

    def send_command(self, cmd, timeout=None, **k):
        self.sent.append(cmd)
        return next((r for prefix, r in self.replies.items()
                     if cmd.upper().startswith(prefix)), "")


@pytest.fixture
def ask(monkeypatch):
    def _script(answers):
        queue = list(answers)

        def take(*a, **k):
            assert queue, f"asked for more input than scripted: {a[:1]}"
            return _Answer(queue.pop(0))

        for name in ("text", "confirm", "checkbox", "select"):
            monkeypatch.setattr(cli.questionary, name, take)
        return queue

    return _script


def writes(console: Console) -> list[str]:
    return [c for c in console.sent if not c.upper().startswith("IPT ")]


def test_adding_a_master_sends_the_id_in_hex(ask):
    ask(["0a", "10.0.0.50"])
    console = Console()
    cli._ip_table_add_master(console)
    assert writes(console) == ["ADDM 0A 10.0.0.50"]


@pytest.mark.parametrize("answers", [
    ["02"],                    # below the usable range
    ["FF"],                    # above it
    ["ten"],
    ["0A", "10.0.0.50 -P:2"],  # extra words in the address
    ["0A", "a;b"],
])
def test_bad_input_sends_nothing(ask, answers):
    ask(answers)
    console = Console()
    cli._ip_table_add_master(console)
    assert console.sent == []


def test_adding_a_peer_validates_the_program(ask):
    ask(["0B", "10.0.0.51", "11"])
    console = Console()
    cli._ip_table_add_peer(console)
    assert console.sent == []

    ask(["0B", "10.0.0.51", "2"])
    cli._ip_table_add_peer(console)
    assert writes(console) == ["ADDPEER 0B 10.0.0.51 -P:2"]


def test_removing_a_master_with_a_hex_id(ask):
    console = Console({"IPT": PIPE_TABLE})
    entries = cli._parse_ipt_output(PIPE_TABLE)
    ask([[entries[1]]])
    cli._ip_table_remove_master(console)
    assert writes(console) == ["REMM 0A panel-b"]


def test_clearing_always_names_a_program(ask):
    ask(["3", True])
    console = Console()
    cli._ip_table_clear(console)
    assert writes(console) == ["IPTABLE -C -P:3"]


def test_clearing_needs_a_program_and_a_yes(ask):
    console = Console()
    ask([""])
    cli._ip_table_clear(console)
    ask(["3", False])
    cli._ip_table_clear(console)
    assert console.sent == []


def test_a_rejected_command_is_not_reported_as_done(ask, capsys):
    ask(["3", True])
    console = Console({"IPTABLE -C": "ERROR: Bad or Incomplete Command"})
    cli._ip_table_clear(console)
    out = capsys.readouterr().out
    assert "FAIL" in out and "cleared" not in out


def test_a_reply_that_looks_like_markup_is_printed_not_parsed(capsys):
    assert cli._report_reply("done [/bold] [x]", "Removed") is True
    assert "[/bold]" in capsys.readouterr().out
