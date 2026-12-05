"""Typed users.toml model: Pydantic validation -> frozen ManagedUser dataclasses."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import tomli_w
from pydantic import BaseModel, ValidationError, field_validator

from devboost.core.errors import DevbootError
from devboost.exec.executor import account_name_problem

_SIZE_RE = re.compile(r"^\d+(\.\d+)?[KMGT]i?B?$|^\d+$")
_CPU_RE = re.compile(r"^\d+%$")
Privilege = Literal["none", "full", "nopasswd", "allowlist"]
#: What a runner account was asked to have of Docker (`devboost runner --containers`).
Containers = Literal["none", "root-daemon"]


class AccountsError(DevbootError):
    """A users.toml entry is invalid, or a reconcile step failed."""


#: What a sudoers line reads as syntax, so no command of the allowlist may carry it:
#: ',' starts another command, a line break another line, a backslash escapes or continues a
#: line, '!' negates, '=' and ':' belong to the user specification itself, '#' starts a
#: comment (the rest of the command would be dropped, and the rule would allow more).
_SUDO_CMD_SYNTAX = ",\\!=:#"


def sudo_command_problem(cmd: str) -> str | None:
    """Why *cmd* cannot be one command of a sudoers allowlist, or None when it can.

    One rule for users.toml, the flags and the form (like ``account_name_problem``): an
    absolute path with no ``..`` component, then its arguments, single-spaced. Nothing
    in it may be read by sudoers as more than this one command.
    """
    if not cmd.isprintable() or any(ch in cmd for ch in _SUDO_CMD_SYNTAX):
        return "no ',', '\\', '!', '=', ':', '#' and no line break or control character"
    words = cmd.split(" ")
    if "" in words:
        return "one space between the command and each argument"
    if "ALL" in words:
        return "ALL is sudoers' word for every command"
    if not words[0].startswith("/"):
        return "the command must be an absolute path"
    if any(".." in word.split("/") for word in words):
        return "no '..' component"
    return None


class UserRow(BaseModel):
    enabled: bool = True
    shell: str = "/bin/bash"
    lock_shell: bool = False
    linger: bool = False
    privilege: Privilege = "none"
    sudo_commands: list[str] = []
    ram: str | None = None
    cpu: str | None = None
    tasks: int | None = None
    disk: str | None = None
    ssh_authorized_keys: list[str] = []
    bootstrap_profiles: list[str] = []
    #: Absent in a row no `devboost runner` has saved since the mode was stored.
    containers: Containers | None = None
    #: `devboost runner` has put the account in the docker group, or found it there,
    #: since ``root-daemon`` was stored: out of it now means its owner took it out.
    docker_group_added: bool = False

    @field_validator("ram", "disk")
    @classmethod
    def _size(cls, v: str | None) -> str | None:
        if v is not None and not _SIZE_RE.match(v):
            raise ValueError(f"invalid size {v!r} (expected e.g. '4G', '512M')")
        return v

    @field_validator("cpu")
    @classmethod
    def _cpu(cls, v: str | None) -> str | None:
        if v is not None and not _CPU_RE.match(v):
            raise ValueError(f"invalid cpu {v!r} (expected e.g. '50%', '200%')")
        return v

    @field_validator("tasks")
    @classmethod
    def _tasks(cls, v: int | None) -> int | None:
        if v is not None and v <= 0:
            raise ValueError("tasks must be a positive integer")
        return v

    @field_validator("sudo_commands")
    @classmethod
    def _abs_cmds(cls, v: list[str]) -> list[str]:
        for c in v:
            problem = sudo_command_problem(c)
            if problem:
                raise ValueError(f"invalid sudo command {c!r} ({problem})")
        return v


@dataclass(frozen=True)
class ManagedUser:
    name: str
    enabled: bool
    shell: str
    lock_shell: bool
    linger: bool
    privilege: Privilege
    sudo_commands: tuple[str, ...]
    ram: str | None
    cpu: str | None
    tasks: int | None
    disk: str | None
    ssh_authorized_keys: tuple[str, ...]
    bootstrap_profiles: tuple[str, ...]
    containers: Containers | None = None
    docker_group_added: bool = False

    def __post_init__(self) -> None:
        # Checked here, once: users.toml, the flags and the form all build a ManagedUser,
        # and the name goes on to `sudo -u`, a sudoers line and file names.
        problem = account_name_problem(self.name)
        if problem:
            raise AccountsError(f"invalid user name {self.name!r} ({problem})")
        for cmd in self.sudo_commands:  # each one becomes part of a sudoers line
            problem = sudo_command_problem(cmd)
            if problem:
                raise AccountsError(f"invalid sudo command {cmd!r} ({problem})")
        if self.privilege == "allowlist" and not self.sudo_commands:
            # Its sudoers line would name no command: refused here, before any apply
            # takes away the drop-in the account has.
            raise AccountsError("privilege allowlist needs at least one sudo command")


def _to_managed(name: str, row: UserRow) -> ManagedUser:
    return ManagedUser(
        name=name, enabled=row.enabled, shell=row.shell, lock_shell=row.lock_shell,
        linger=row.linger, privilege=row.privilege, sudo_commands=tuple(row.sudo_commands),
        ram=row.ram, cpu=row.cpu, tasks=row.tasks, disk=row.disk,
        ssh_authorized_keys=tuple(row.ssh_authorized_keys),
        bootstrap_profiles=tuple(row.bootstrap_profiles), containers=row.containers,
        docker_group_added=row.docker_group_added,
    )


def users_path() -> Path:
    return Path(os.environ.get("DEVBOOST_USERS_PATH", "/etc/devboost/users.toml"))


class Users(dict[str, ManagedUser]):
    """The managed users of one users.toml, and the entries that could not be read.

    ``invalid`` maps a stored name to its raw row and the reason it was refused. One bad
    entry never hides the others, and ``dump_users_toml`` writes the raw rows back as
    they were: a command that loads, changes and saves does not drop an entry it could
    not read (its account, sudoers file and caps would stay behind, unlisted).
    """

    def __init__(self) -> None:
        super().__init__()
        self.invalid: dict[str, tuple[object, str]] = {}

    def names(self) -> set[str]:
        """Every stored name. An entry that could not be read names an account
        dev-boost manages all the same."""
        return {*self, *self.invalid}


def load_users(path: Path | None = None) -> Users:
    p = path or users_path()
    out = Users()
    if not p.exists():
        return out
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    for key, raw in data.get("users", {}).items():
        name = str(key)
        try:
            out[name] = _to_managed(name, UserRow.model_validate(raw))
        except ValidationError as exc:
            why = "; ".join(
                f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
                for err in exc.errors()
            )
            out.invalid[name] = (raw, why)
        except AccountsError as exc:
            out.invalid[name] = (raw, str(exc))
    return out


def teardown_user(name: str, raw: object) -> ManagedUser | None:
    """What ``delete`` tears down for an entry that could not be read.

    A row with a usable name still names a real account: it is torn down like any other,
    from the defaults plus the row's disk quota when that part is readable. None when
    the name itself is refused: such a name is never handed to a system tool.
    """
    if account_name_problem(name):
        return None
    disk = raw.get("disk") if isinstance(raw, dict) else None
    row = UserRow(disk=disk if isinstance(disk, str) and _SIZE_RE.match(disk) else None)
    return _to_managed(name, row)


def dump_users_toml(users: Mapping[str, ManagedUser]) -> str:
    """Serialize managed users to a users.toml string (pure; no I/O)."""
    table: dict[str, object] = {}
    for name, u in users.items():
        row: dict[str, object] = {
            "enabled": u.enabled, "shell": u.shell, "lock_shell": u.lock_shell,
            "linger": u.linger, "privilege": u.privilege,
            "sudo_commands": list(u.sudo_commands),
            "ssh_authorized_keys": list(u.ssh_authorized_keys),
            "bootstrap_profiles": list(u.bootstrap_profiles),
        }
        for k, v in (
            ("ram", u.ram), ("cpu", u.cpu), ("tasks", u.tasks), ("disk", u.disk),
            ("containers", u.containers),
        ):
            if v is not None:
                row[k] = v
        if u.docker_group_added:
            row["docker_group_added"] = True
        table[name] = row
    for name, (raw, _why) in getattr(users, "invalid", {}).items():
        table.setdefault(name, raw)  # an unreadable entry is kept exactly as it was
    return tomli_w.dumps({"users": table})
