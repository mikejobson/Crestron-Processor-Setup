"""User accounts on a device: reading them, and the rules for changing them.

The account commands are how an operator locks themselves — or everyone —
out of a processor, so everything that decides whether a change is safe
lives here, away from the prompts, where it can be tested.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .ssh import reply_error

# Standard Crestron access levels (display names) and their group names.
# LISTUSERS shows singular access levels; ADDUSERTOGROUP needs plural group names.
ACCESS_LEVELS = ["Administrator", "Programmer", "Operator", "User", "Connect"]
LEVEL_TO_GROUP = {
    "Administrator": "Administrators",
    "Programmer": "Programmers",
    "Operator": "Operators",
    "User": "Users",
    "Connect": "Connections",
}
ADMIN_LEVEL = "Administrator"
ADMIN_GROUP = LEVEL_TO_GROUP[ADMIN_LEVEL]

# Words that mean an account command did not do what was asked.  The
# replies are not all documented and do not all begin with ERROR, so this
# errs toward reporting a failure.
_FAILURE_WORDS = (
    "error", "fail", "invalid", "unable", "could not", "cannot", "can't",
    "not found", "does not exist", "doesn't exist", "already exist", "denied",
    "not allowed", "not supported", "no such", "does not meet",
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass
class UserInfo:
    """Parsed row from LISTUSERS pipe-delimited table."""
    username: str
    access_level: str
    groups: str

    def group_list(self) -> list[str]:
        return [g.strip() for g in self.groups.split(",") if g.strip()]


def parse_listusers(raw: str) -> list[UserInfo]:
    """Parse LISTUSERS pipe-delimited table output.

    Expected format:
        TableStart: [ User List ]
        User                 | Access Level         | Groups
        ---------------------+----------------------+---------------------
        admin                | Administrator        | Administrators
        tech                 | None                 |
    """
    users: list[UserInfo] = []
    in_data = False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Separator line marks the start of data rows
        if stripped.startswith("---") and "+" in stripped:
            in_data = True
            continue
        if not in_data:
            continue
        if "|" not in stripped:
            continue
        parts = [p.strip() for p in stripped.split("|")]
        if len(parts) < 2:
            continue
        username = parts[0]
        if not username:
            continue
        access_level = parts[1] if len(parts) > 1 else ""
        groups = parts[2] if len(parts) > 2 else ""
        users.append(UserInfo(
            username=username,
            access_level=access_level if access_level.lower() != "none" else "",
            groups=groups,
        ))
    return users


def same_user(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def find_user(users: list[UserInfo], name: str) -> UserInfo | None:
    return next((u for u in users if same_user(u.username, name)), None)


def is_admin(user: UserInfo) -> bool:
    if user.access_level.casefold() == ADMIN_LEVEL.casefold():
        return True
    return any(g.casefold() == ADMIN_GROUP.casefold() for g in user.group_list())


def administrators(users: list[UserInfo]) -> list[UserInfo]:
    return [u for u in users if is_admin(u)]


def reply_problem(reply: str) -> str | None:
    """Why an account command's reply does not count as success, or None."""
    error = reply_error(reply)
    if error:
        return error
    for line in reply.splitlines():
        lowered = line.lower()
        if any(word in lowered for word in _FAILURE_WORDS):
            return line.strip()
    return None


def name_problem(name: str) -> str | None:
    """Why ``name`` cannot be used as a user name in a console command."""
    if not name or not name.strip():
        return "A user name is required"
    if _CONTROL_RE.search(name) or any(c.isspace() for c in name):
        return "A user name cannot contain spaces or control characters"
    if name[0] in "-/":
        return "A user name cannot begin with '-' or '/'"
    return None


def password_problem(password: str) -> str | None:
    """Why ``password`` cannot be set with ADDUSER / RESETPASSWORD.

    The password is a word of a console command (``-P:password``), so a
    space would end it early and the account would get a password nobody
    typed.
    """
    if not password:
        return "A password is required"
    if _CONTROL_RE.search(password) or any(c.isspace() for c in password):
        return ("A password set from this tool cannot contain spaces or "
                "control characters — the console would cut it short")
    return None


def _last_admin_problem(users: list[UserInfo], target: UserInfo, what: str) -> str | None:
    if not is_admin(target):
        return None
    if len(administrators(users)) <= 1:
        return (f"'{target.username}' is the only administrator on this device — "
                f"{what} would leave nobody able to manage it. Make another "
                "administrator first")
    return None


def delete_problem(users: list[UserInfo], target_name: str, me: str) -> str | None:
    """Why ``target_name`` must not be deleted by the session of ``me``."""
    if same_user(target_name, me):
        return (f"You are logged in as '{target_name}'. Log in as another "
                "administrator to delete this account")
    target = find_user(users, target_name)
    if target is None:
        return f"'{target_name}' is not in the device's user list"
    return _last_admin_problem(users, target, "deleting it")


def level_change_problem(users: list[UserInfo], target_name: str,
                         new_level: str, me: str) -> str | None:
    """Why ``target_name`` must not be moved to ``new_level``."""
    if new_level not in LEVEL_TO_GROUP:
        return f"'{new_level}' is not an access level"
    target = find_user(users, target_name)
    if target is None:
        return f"'{target_name}' is not in the device's user list"
    if new_level == ADMIN_LEVEL or not is_admin(target):
        return None
    if same_user(target_name, me):
        return (f"You are logged in as '{target_name}'. Lowering your own "
                "access would end your ability to manage this device from "
                "this session; log in as another administrator to do it")
    return _last_admin_problem(users, target, "lowering its access")


def cannot_see_admins(users: list[UserInfo]) -> bool:
    """True when the list does not say who the administrators are.

    The last-administrator rule cannot be applied then, and the operator
    is told so before confirming.
    """
    return not administrators(users)


def access_groups_to_leave(user: UserInfo, new_level: str) -> list[str]:
    """The access-level groups ``user`` is in other than the new one."""
    keep = LEVEL_TO_GROUP[new_level].casefold()
    names = {n.casefold() for pair in LEVEL_TO_GROUP.items() for n in pair}
    return [g for g in user.group_list()
            if g.casefold() in names and g.casefold() != keep
            and g.casefold() != new_level.casefold()]
