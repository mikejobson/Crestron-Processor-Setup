"""Tests for batch-file loading and the batch provisioning flow."""

from __future__ import annotations

import pytest

from crestron_setup import cli
from crestron_setup.batch import BatchFileError, load_batch
from crestron_setup.models import Config, Profile


def write(tmp_path, name, text, encoding="utf-8"):
    path = tmp_path / name
    path.write_text(text, encoding=encoding)
    return path


def problems(path, profiles=()):
    with pytest.raises(BatchFileError) as excinfo:
        load_batch(path, known_profiles=profiles)
    return excinfo.value.problems


# ── well-formed files ─────────────────────────────────────────────────── #


def test_csv_rows_are_loaded(tmp_path):
    path = write(tmp_path, "b.csv",
                 "hostname,username,password,profile\n"
                 "10.0.0.10,admin,Secret 1,\n"
                 "10.0.0.11,,,\n")
    first, second = load_batch(path)
    assert (first.host, first.username, first.password) == ("10.0.0.10", "admin", "Secret 1")
    assert first.has_credentials and first.row == 2
    assert not second.has_credentials and second.profile is None


def test_csv_saved_by_excel_with_a_byte_order_mark_loads(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,username,password\n10.0.0.10,,\n",
                 encoding="utf-8-sig")
    assert [e.host for e in load_batch(path)] == ["10.0.0.10"]


def test_the_shipped_examples_load():
    for name in ("examples/batch.csv", "examples/batch.yaml"):
        entries = load_batch(name, known_profiles=["touch-panels"])
        assert [e.host for e in entries][0] == "192.168.1.10"
        assert entries[0].has_credentials and not entries[-1].has_credentials


def test_header_names_are_case_and_space_insensitive(tmp_path):
    path = write(tmp_path, "b.csv", " Hostname , Username,PASSWORD\n10.0.0.10,admin,pw\n")
    assert load_batch(path)[0].username == "admin"


def test_yaml_devices_are_loaded(tmp_path):
    path = write(tmp_path, "b.yaml",
                 "devices:\n"
                 "  - hostname: 10.0.0.10\n    username: admin\n    password: 'pw'\n"
                 "  - 10.0.0.11\n"
                 "  - ip: 10.0.0.12\n    profile: panels\n")
    a, b, c = load_batch(path, known_profiles=["panels"])
    assert a.password == "pw"
    assert b.host == "10.0.0.11" and not b.has_credentials
    assert c.host == "10.0.0.12" and c.profile == "panels"


def test_a_password_keeps_its_leading_and_trailing_spaces(tmp_path):
    path = write(tmp_path, "b.yaml",
                 "devices:\n  - hostname: h\n    username: admin\n    password: ' pw '\n")
    assert load_batch(path)[0].password == " pw "


def test_the_profile_name_default_means_no_profile(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,profile\n10.0.0.10,default\n")
    assert load_batch(path)[0].profile is None


# ── values YAML would silently change ─────────────────────────────────── #


@pytest.mark.parametrize("literal, read_as", [
    ("0123456", "42798"),   # octal
    ("12345678", "12345678"),
    ("yes", "True"),
    ("1e5", None),          # PyYAML keeps this as text; must load unchanged
    ("3.14", "3.14"),
])
def test_an_unquoted_yaml_password_is_never_coerced(tmp_path, literal, read_as):
    path = write(tmp_path, "b.yaml",
                 f"devices:\n  - hostname: h\n    username: admin\n    password: {literal}\n")
    if read_as is None:
        assert load_batch(path)[0].password == literal
        return
    (problem,) = problems(path)
    assert "'password' must be text" in problem and "quotes" in problem


def test_an_empty_yaml_value_is_absent_not_the_word_none(tmp_path):
    path = write(tmp_path, "b.yaml",
                 "devices:\n  - hostname: h\n    username:\n    password:\n")
    (entry,) = load_batch(path)
    assert not entry.has_credentials
    assert entry.username == "" and entry.password == ""


# ── rows that must be refused ─────────────────────────────────────────── #


def test_username_without_password_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,username,password\n10.0.0.10,alice,\n")
    (problem,) = problems(path)
    assert "Row 2" in problem and "username without a password" in problem


def test_password_without_username_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,username,password\n10.0.0.10,,pw\n")
    (problem,) = problems(path)
    assert "password without a username" in problem


def test_a_duplicate_host_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", "hostname\nproc-a\nPROC-A\n")
    (problem,) = problems(path)
    assert "Row 3" in problem and "already listed on row 2" in problem


def test_a_missing_hostname_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,username,password\n,admin,pw\n")
    assert "no hostname" in problems(path)[0]


def test_an_unknown_profile_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,profile\n10.0.0.10,touch-panel\n")
    (problem,) = problems(path, profiles=["touch-panels"])
    assert "'touch-panel' is not in your config" in problem
    assert "touch-panels" in problem


def test_a_misspelt_column_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,username,pasword\n10.0.0.10,admin,pw\n")
    assert any("unknown column 'pasword'" in p for p in problems(path))


def test_a_row_with_extra_cells_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", "hostname,username,password\n10.0.0.10,admin,pw,extra\n")
    assert "more cells than the header" in problems(path)[0]


def test_a_line_break_inside_a_cell_is_refused(tmp_path):
    path = write(tmp_path, "b.csv", 'hostname,username,password\n10.0.0.10,"ad\nmin",pw\n')
    assert "control character" in problems(path)[0]


def test_every_problem_is_reported_at_once(tmp_path):
    path = write(tmp_path, "b.csv",
                 "hostname,username,password\n"
                 ",admin,pw\n"
                 "10.0.0.11,alice,\n"
                 "10.0.0.12,,\n")
    found = problems(path)
    assert len(found) == 2
    assert "Row 2" in found[0] and "Row 3" in found[1]


@pytest.mark.parametrize("name, text, expected", [
    ("b.txt", "hostname\nh\n", "Unsupported file type"),
    ("b.csv", "hostname,username,password\n", "No devices"),
    ("b.yaml", "- just\n- a list\n", "top-level 'devices'"),
    ("b.yaml", "devices: nope\n", "must be a list"),
    ("b.yaml", "devices: [unclosed\n", "Not valid YAML"),
])
def test_unusable_files_are_reported(tmp_path, name, text, expected):
    assert expected in problems(write(tmp_path, name, text))[0]


# ── the flow ──────────────────────────────────────────────────────────── #


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


@pytest.fixture
def batch_flow(monkeypatch):
    """Run the batch flow with scripted answers; report what would have run."""
    ran: list[dict] = []

    def fake_run(action, devices, creds, profiles, config):
        ran.append({"action": action, "hosts": [d.ip for d in devices],
                    "creds": creds, "profiles": profiles,
                    "install_firmware": config.install_firmware})
        return []

    monkeypatch.setattr(cli, "_run_parallel_batch", fake_run)
    monkeypatch.setattr(cli, "_show_parallel_summary", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_check_first_boot_states", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_header", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_pause", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_prompt_credentials", lambda *a, **k: ("shared", "SharedPw"))

    def _run(path, answers, config=None):
        queue = [str(path), *answers]

        def take(*args, **kwargs):
            assert queue, f"flow asked for more input than scripted: {args[:1]}"
            return _Answer(queue.pop(0))

        for name in ("select", "checkbox", "text", "confirm", "password", "path"):
            monkeypatch.setattr(cli.questionary, name, take)
        cli._flow_batch_provision(config or Config())
        assert not queue, f"scripted answers left unused: {queue}"
        return ran

    return _run


CSV = ("hostname,username,password\n"
       "10.0.0.10,alice,AlicePw\n"
       "10.0.0.11,,\n")


def test_row_credentials_are_never_mixed_with_the_shared_ones(tmp_path, batch_flow):
    ran = batch_flow(write(tmp_path, "b.csv", CSV), ["dry_run", False])
    assert ran[0]["creds"] == [("alice", "AlicePw"), ("shared", "SharedPw")]


def test_a_dry_run_needs_no_confirmation(tmp_path, batch_flow):
    ran = batch_flow(write(tmp_path, "b.csv", CSV), ["dry_run", False])
    assert ran[0]["action"] == "dry_run"


def test_provisioning_runs_only_after_confirmation(tmp_path, batch_flow):
    ran = batch_flow(write(tmp_path, "b.csv", CSV), ["provision", False, True])
    assert ran[0]["action"] == "provision"


def test_declining_the_confirmation_runs_nothing(tmp_path, batch_flow):
    assert batch_flow(write(tmp_path, "b.csv", CSV), ["provision", False, False]) == []


def test_an_invalid_file_runs_nothing(tmp_path, batch_flow):
    bad = write(tmp_path, "b.csv", "hostname,username,password\n10.0.0.10,alice,\n")
    assert batch_flow(bad, []) == []


def test_rows_without_a_profile_use_the_shared_selection(tmp_path, batch_flow):
    config = Config()
    config.profiles["panels"] = Profile()
    config.profiles["racks"] = Profile()
    path = write(tmp_path, "b.csv", "hostname,profile\n10.0.0.10,panels\n10.0.0.11,\n")
    ran = batch_flow(path, ["dry_run", "racks", False], config=config)
    assert ran[0]["profiles"] == ["panels", "racks"]


# ── parallel runner ───────────────────────────────────────────────────── #


def test_parallel_workers_are_capped():
    assert cli._parallel_workers(1) == 1
    assert cli._parallel_workers(3) == 3
    assert cli._parallel_workers(500) == cli.MAX_PARALLEL_DEVICES


def test_one_devices_crash_is_recorded_not_raised(monkeypatch):
    from crestron_setup.models import Device

    def explode(dev, *args, **kwargs):
        if dev.ip == "bad":
            raise ValueError("boom")
        return True, kwargs["tracker"], {"host": dev.ip}

    monkeypatch.setattr(cli, "provision_device", explode)
    monkeypatch.setattr(cli, "_clear", lambda: None)
    results = cli._run_parallel_batch(
        "provision", [Device(ip="good"), Device(ip="bad")],
        [("u", "p"), ("u", "p")], [None, None], Config())
    good, bad = results
    assert good.success
    assert not bad.success
    assert "fail" in bad.tracker.statuses
    assert "boom" in " ".join(bad.tracker.details)


def test_firmware_is_left_alone_unless_asked_for(tmp_path, batch_flow):
    ran = batch_flow(write(tmp_path, "b.csv", CSV), ["provision", False, True])
    assert ran[0]["install_firmware"] is False


def test_the_firmware_answer_reaches_the_run_but_not_the_saved_config(tmp_path, batch_flow):
    config = Config()
    ran = batch_flow(write(tmp_path, "b.csv", CSV), ["provision", True, True],
                     config=config)
    assert ran[0]["install_firmware"] is True
    assert config.install_firmware is False


def test_cancelling_the_firmware_question_runs_nothing(tmp_path, batch_flow):
    assert batch_flow(write(tmp_path, "b.csv", CSV), ["provision", None]) == []
