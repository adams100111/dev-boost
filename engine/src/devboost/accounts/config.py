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


class AccountsError(DevbootError):
    """A users.toml entry is invalid, or a reconcile step failed."""


class _UserRow(BaseModel):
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
            if not c.startswith("/"):
                raise ValueError(f"sudo command must be an absolute path: {c!r}")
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

    def __post_init__(self) -> None:
        # Checked here, once: users.toml, the flags and the form all build a ManagedUser,
        # and the name goes on to `sudo -u`, a sudoers line and file names.
        problem = account_name_problem(self.name)
        if problem:
            raise AccountsError(f"invalid user name {self.name!r} ({problem})")


def _to_managed(name: str, row: _UserRow) -> ManagedUser:
    return ManagedUser(
        name=name, enabled=row.enabled, shell=row.shell, lock_shell=row.lock_shell,
        linger=row.linger, privilege=row.privilege, sudo_commands=tuple(row.sudo_commands),
        ram=row.ram, cpu=row.cpu, tasks=row.tasks, disk=row.disk,
        ssh_authorized_keys=tuple(row.ssh_authorized_keys),
        bootstrap_profiles=tuple(row.bootstrap_profiles),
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


def load_users(path: Path | None = None) -> Users:
    p = path or users_path()
    out = Users()
    if not p.exists():
        return out
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    for key, raw in data.get("users", {}).items():
        name = str(key)
        try:
            out[name] = _to_managed(name, _UserRow.model_validate(raw))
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
    row = _UserRow(disk=disk if isinstance(disk, str) and _SIZE_RE.match(disk) else None)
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
        for k, v in (("ram", u.ram), ("cpu", u.cpu), ("tasks", u.tasks), ("disk", u.disk)):
            if v is not None:
                row[k] = v
        table[name] = row
    for name, (raw, _why) in getattr(users, "invalid", {}).items():
        table.setdefault(name, raw)  # an unreadable entry is kept exactly as it was
    return tomli_w.dumps({"users": table})
