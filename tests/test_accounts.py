"""Account management: nobody is locked out of a device by this tool."""

from __future__ import annotations

import io

import pytest
from rich.console import Console as RichConsole

from crestron_setup import accounts, cli
from crestron_setup.accounts import UserInfo

LISTING = """\
TableStart: [ User List ]
User                 | Access Level         | Groups
---------------------+----------------------+---------------------
admin                | Administrator        | Administrators
second               | Administrator        | Administrators
panel                | Operator             | Operators
both                 | Administrator        | Administrators, Operators
guest                | None                 |
"""


# ── reading the list ──────────────────────────────────────────────────── #


def test_the_user_list_is_read():
    users = accounts.parse_listusers(LISTING)
    assert [u.username for u in users] == ["admin", "second", "panel", "both", "guest"]
    assert users[4].access_level == "" and users[4].group_list() == []
    assert users[3].group_list() == ["Administrators", "Operators"]
    assert [u.username for u in accounts.administrators(users)] == ["admin", "second", "both"]


def test_an_administrator_is_recognised_by_level_or_group():
    assert accounts.is_admin(UserInfo("a", "Administrator", ""))
    assert accounts.is_admin(UserInfo("a", "", "Operators, administrators"))
    assert not accounts.is_admin(UserInfo("a", "Operator", "Operators"))


def test_the_old_names_still_work_from_cli():
    assert cli._parse_listusers(LISTING)[0].username == "admin"
    assert cli._LEVEL_TO_GROUP["Connect"] == "Connections"


# ── the rules ─────────────────────────────────────────────────────────── #


def users(*rows):
    return [UserInfo(*row) for row in rows]


ADMIN = ("admin", "Administrator", "Administrators")
SECOND = ("second", "Administrator", "Administrators")
PANEL = ("panel", "Operator", "Operators")


def test_you_cannot_delete_the_account_you_are_logged_in_with():
    problem = accounts.delete_problem(users(ADMIN, SECOND), "Admin", me="admin")
    assert "logged in as" in problem


def test_the_last_administrator_cannot_be_deleted():
    problem = accounts.delete_problem(users(ADMIN, PANEL), "admin", me="someone-else")
    assert "only administrator" in problem


def test_another_administrator_can_be_deleted_when_one_remains():
    assert accounts.delete_problem(users(ADMIN, SECOND, PANEL), "second", me="admin") is None


def test_an_ordinary_user_can_be_deleted():
    assert accounts.delete_problem(users(ADMIN, PANEL), "panel", me="admin") is None


def test_a_user_that_is_not_listed_is_not_deleted():
    assert "not in the device's user list" in accounts.delete_problem(
        users(ADMIN), "ghost", me="admin")


def test_you_cannot_lower_your_own_access():
    problem = accounts.level_change_problem(users(ADMIN, SECOND), "admin", "Operator", me="ADMIN")
    assert "Lowering your own access" in problem


def test_the_last_administrator_cannot_be_lowered():
    problem = accounts.level_change_problem(users(ADMIN, PANEL), "admin", "User", me="x")
    assert "only administrator" in problem


def test_raising_someone_is_always_allowed():
    assert accounts.level_change_problem(
        users(ADMIN, PANEL), "panel", "Administrator", me="admin") is None


def test_lowering_one_of_two_administrators_is_allowed():
    assert accounts.level_change_problem(
        users(ADMIN, SECOND), "second", "Operator", me="admin") is None


def test_an_unknown_level_is_refused():
    assert "not an access level" in accounts.level_change_problem(
        users(ADMIN), "admin", "Root", me="x")


def test_the_groups_to_leave_are_the_other_access_groups_only():
    user = UserInfo("u", "Administrator", "Administrators, Operators, Lighting, Users")
    assert accounts.access_groups_to_leave(user, "Operator") == ["Administrators", "Users"]
    assert accounts.access_groups_to_leave(UserInfo("u", "", ""), "User") == []


@pytest.mark.parametrize("name, ok", [
    ("tech", True), ("DOMAIN\\tech", True), ("first.last", True),
    ("", False), ("   ", False), ("two words", False), ("tab\tbed", False),
    ("-N:admin", False), ("/Y", False), ("new\rREBOOT", False),
])
def test_user_names_that_would_break_a_command_are_refused(name, ok):
    assert (accounts.name_problem(name) is None) is ok


@pytest.mark.parametrize("password, ok", [
    ("S3cret!pass", True), ("pässwörd-9", True),
    ("", False), ("two words", False), ("line\nbreak", False), ("nul\x00", False),
])
def test_passwords_that_would_be_cut_short_are_refused(password, ok):
    assert (accounts.password_problem(password) is None) is ok


@pytest.mark.parametrize("reply, bad", [
    ("", False),
    ("User added to group.", False),
    ("ERROR: User does not exist", True),
    ("Bad or Incomplete Command", True),
    ("Failed to add user", True),
    ("User already exists", True),
    ("Password does not meet the complexity rules", True),
    ("Access denied", True),
])
def test_what_counts_as_a_refusal(reply, bad):
    assert (accounts.reply_problem(reply) is not None) is bad


# ── the menu, against a fake device ───────────────────────────────────── #


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


class Device:
    """A console that keeps a user table and answers the account commands."""

    host = "10.0.0.5"

    def __init__(self, *rows, refuse=()):
        self.users = {name: (level, [g.strip() for g in groups.split(",") if g.strip()])
                      for name, level, groups in rows}
        self.refuse = dict(refuse)      # command prefix → reply
        self.silent = set()             # command prefixes accepted but ignored
        self.sent: list[str] = []

    def writes(self):
        return [c for c in self.sent if not c.startswith("LISTUSERS")]

    def _arg(self, cmd, flag):
        return next(p[len(flag):] for p in cmd.split() if p.startswith(flag))

    def send_command(self, cmd, timeout=None, **_k):
        self.sent.append(cmd)
        for prefix, reply in self.refuse.items():
            if cmd.startswith(prefix):
                return reply
        if any(cmd.startswith(prefix) for prefix in self.silent):
            return ""
        verb = cmd.split()[0]
        if verb == "LISTUSERS":
            lines = ["TableStart: [ User List ]",
                     "User | Access Level | Groups", "-----+-----+-----"]
            for name, (level, groups) in self.users.items():
                lines.append(f"{name} | {level or 'None'} | {', '.join(groups)}")
            return "\r\n".join(lines)
        if verb == "ADDUSER":
            self.users[self._arg(cmd, "-N:")] = ("", [])
        elif verb == "DELETEUSER":
            self.users.pop(cmd.split()[1], None)
        elif verb == "ADDUSERTOGROUP":
            name, group = self._arg(cmd, "-N:"), self._arg(cmd, "-G:")
            level, groups = self.users[name]
            self.users[name] = (self._level(groups + [group]), groups + [group])
        elif verb == "REMOVEUSERFROMGROUP":
            name, group = self._arg(cmd, "-N:"), self._arg(cmd, "-G:")
            groups = [g for g in self.users[name][1] if g != group]
            self.users[name] = (self._level(groups), groups)
        return ""

    @staticmethod
    def _level(groups):
        for level, group in accounts.LEVEL_TO_GROUP.items():
            if group in groups:
                return level
        return ""


@pytest.fixture
def menu(monkeypatch):
    """Script the prompts; capture what is printed."""
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", RichConsole(file=out, width=300))
    monkeypatch.setattr(cli, "_activate_new_account",
                        lambda host, user, pw: activated.append(user))
    activated: list[str] = []

    def _script(answers):
        queue = list(answers)

        def take(*a, **k):
            assert queue, f"asked for more input than scripted: {a[:1]}"
            answer = queue.pop(0)
            if callable(answer):           # pick from the offered choices
                answer = answer(k.get("choices") or (a[1] if len(a) > 1 else None))
            return _Answer(answer)

        for name in ("text", "confirm", "password", "select"):
            monkeypatch.setattr(cli.questionary, name, take)
        return queue

    _script.output = out.getvalue
    _script.activated = activated
    return _script


def pick(username):
    """Choose the user-list entry for ``username`` (its value is a UserInfo)."""
    return lambda choices: next(c.value for c in choices if c.value.username == username)


def test_deleting_yourself_is_refused_before_anything_is_sent(menu):
    menu(["admin"])
    device = Device(ADMIN, SECOND)
    cli._account_delete_user(device, me="admin")
    assert device.writes() == []
    assert "logged in as" in menu.output() and "Nothing was sent" in menu.output()


def test_deleting_the_last_administrator_is_refused(menu):
    menu(["admin"])
    device = Device(ADMIN, PANEL)
    cli._account_delete_user(device, me="domain\\me")
    assert device.writes() == []
    assert "only administrator" in menu.output()


def test_a_user_is_deleted_after_confirmation(menu):
    menu(["panel", True])
    device = Device(ADMIN, PANEL)
    cli._account_delete_user(device, me="admin")
    assert device.writes() == ["DELETEUSER panel /Y"]
    assert "User 'panel' deleted." in menu.output()


def test_declining_the_confirmation_deletes_nothing(menu):
    menu(["panel", False])
    device = Device(ADMIN, PANEL)
    cli._account_delete_user(device, me="admin")
    assert device.writes() == []


def test_a_delete_the_device_ignored_is_not_reported_as_done(menu):
    menu(["panel", True])
    device = Device(ADMIN, PANEL)
    device.silent.add("DELETEUSER")
    cli._account_delete_user(device, me="admin")
    assert "still listed" in menu.output()


def test_a_refused_delete_is_reported(menu):
    menu(["panel", True])
    device = Device(ADMIN, PANEL, refuse={"DELETEUSER": "ERROR: Authentication level too low"})
    cli._account_delete_user(device, me="admin")
    assert "Authentication level too low" in menu.output()
    assert "deleted." not in menu.output()


def test_an_unreadable_list_is_said_before_a_delete(menu):
    menu(["panel", False])
    device = Device(("admin", "", ""), ("panel", "", ""))
    cli._account_delete_user(device, me="admin")
    assert "cannot check that one will be left" in menu.output()


def test_a_level_change_adds_before_it_removes(menu):
    menu([pick("panel"), "Programmer"])
    device = Device(ADMIN, PANEL)
    cli._account_change_level(device, me="admin")
    assert device.writes() == [
        "ADDUSERTOGROUP -N:panel -G:Programmers",
        "REMOVEUSERFROMGROUP -N:panel -G:Operators",
    ]
    assert "'panel' is now Programmer." in menu.output()


def test_a_failed_add_leaves_the_old_access_in_place(menu):
    menu([pick("panel"), "Programmer"])
    device = Device(ADMIN, PANEL, refuse={"ADDUSERTOGROUP": "ERROR: Group does not exist"})
    cli._account_change_level(device, me="admin")
    assert device.writes() == ["ADDUSERTOGROUP -N:panel -G:Programmers"]
    assert device.users["panel"] == ("Operator", ["Operators"])
    assert "left as it was" in menu.output()


def test_a_failed_remove_is_not_reported_as_a_clean_change(menu):
    menu([pick("second"), "Operator"])
    device = Device(ADMIN, SECOND, refuse={"REMOVEUSERFROMGROUP": "ERROR: not permitted"})
    cli._account_change_level(device, me="admin")
    assert "still in Administrators" in menu.output()
    assert "is now Operator" not in menu.output()


def test_lowering_yourself_is_refused(menu):
    menu([pick("admin"), "Operator"])
    device = Device(ADMIN, SECOND)
    cli._account_change_level(device, me="admin")
    assert device.writes() == []
    assert "Lowering your own access" in menu.output()


def test_lowering_the_last_administrator_is_refused(menu):
    menu([pick("admin"), "Operator"])
    device = Device(ADMIN, PANEL)
    cli._account_change_level(device, me="other")
    assert device.writes() == []
    assert "only administrator" in menu.output()


def test_a_new_user_is_checked_created_and_activated(menu):
    menu(["tech", "S3cret!pass", "S3cret!pass", "Operator"])
    device = Device(ADMIN)
    cli._account_create_user(device)
    assert device.writes() == [
        "ADDUSER -N:tech -P:S3cret!pass",
        "ADDUSERTOGROUP -N:tech -G:Operators",
    ]
    assert menu.activated == ["tech"]
    assert "S3cret!pass" not in menu.output()


@pytest.mark.parametrize("answers, said", [
    (["two words"], "cannot contain spaces"),
    (["admin"], "already exists"),
    (["tech", "has space"], "cannot contain spaces"),
    (["tech", "S3cret!pass", "different"], "do not match"),
])
def test_a_user_that_cannot_be_created_sends_nothing(menu, answers, said):
    menu(answers)
    device = Device(ADMIN)
    cli._account_create_user(device)
    assert device.writes() == []
    assert said in menu.output()
    assert menu.activated == []


def test_a_refused_new_user_is_not_activated(menu):
    menu(["tech", "S3cret!pass", "S3cret!pass"])
    device = Device(ADMIN, refuse={"ADDUSER ": "Password does not meet the complexity rules"})
    cli._account_create_user(device)
    assert "does not meet" in menu.output()
    assert menu.activated == []


def test_a_user_left_without_a_level_is_said_plainly(menu):
    menu(["tech", "S3cret!pass", "S3cret!pass", "Operator"])
    device = Device(ADMIN, refuse={"ADDUSERTOGROUP": "ERROR: Group does not exist"})
    cli._account_create_user(device)
    assert "exists but has no access level" in menu.output()


def test_resetting_your_own_password_hands_back_the_new_one(menu):
    menu(["admin", "N3w!pass", "N3w!pass"])
    device = Device(ADMIN, PANEL)
    assert cli._account_reset_password(device, me="admin") == "N3w!pass"
    assert device.writes() == ["RESETPASSWORD -N:admin -P:N3w!pass"]
    assert "account you are logged in with" in menu.output()
    assert "N3w!pass" not in menu.output()


def test_resetting_someone_elses_password_does_not(menu):
    menu(["panel", "N3w!pass", "N3w!pass"])
    device = Device(ADMIN, PANEL)
    assert cli._account_reset_password(device, me="admin") is None
    assert "Password reset for 'panel'." in menu.output()


def test_a_refused_reset_is_not_handed_back(menu):
    menu(["admin", "N3w!pass", "N3w!pass"])
    device = Device(ADMIN, refuse={"RESETPASSWORD": "ERROR: Invalid password"})
    assert cli._account_reset_password(device, me="admin") is None
    assert "Invalid password" in menu.output()
