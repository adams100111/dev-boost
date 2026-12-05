"""The `accounts` sub-app: create/list/edit/disable/enable/delete/apply managed users."""

from __future__ import annotations

import getpass
import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from devboost.accounts import bootstrap as bs
from devboost.accounts import reconcile
from devboost.accounts.config import (
    AccountsError,
    ManagedUser,
    Privilege,
    Users,
    load_users,
    teardown_user,
    users_path,
)
from devboost.accounts.form import merge_flags, provisioning_hint, run_form
from devboost.core import log, osinfo
from devboost.core.errors import DevbootError
from devboost.core.settings import settings
from devboost.exec.executor import RealExecutor
from devboost.model import Ctx

app = typer.Typer(help="Manage self-contained, resource-capped sandbox users.")


def _ctx() -> Ctx:
    return Ctx(os=osinfo.detect(), ex=RealExecutor())


def load_registry() -> Users:
    """users.toml, with every entry that could not be read reported once.

    A bad entry is named with its reason and the other users stay usable; it is kept in
    the file until it is fixed by hand or removed with `accounts delete`.
    """
    users = load_users()
    for name, (_raw, why) in users.invalid.items():
        log.warn(
            f"{users_path()}: entry {name!r} is not usable ({why}) — fix it there or "
            "remove it with 'devboost accounts delete'; the other users are not affected"
        )
    return users


def _save_local(users: Mapping[str, ManagedUser]) -> None:
    """Persist users.toml. Overridden in tests; production uses reconcile.save."""
    reconcile.save(_ctx(), users)


@app.command()
def create(
    name: Annotated[str, typer.Argument(help="username")] = "",
    ram: Annotated[str, typer.Option("--ram", help="RAM cap, e.g. 4G")] = "",
    cpu: Annotated[str, typer.Option("--cpu", help="CPU cap, e.g. 50%")] = "",
    disk: Annotated[str, typer.Option("--disk", help="disk quota, e.g. 20G")] = "",
    tasks: Annotated[int, typer.Option("--tasks", help="max processes")] = 0,
    privilege: Annotated[str, typer.Option("--privilege")] = "none",
    sudo_cmd: Annotated[
        list[str], typer.Option("--sudo-cmd", help="allowlist cmd (repeatable)")
    ] = [],  # noqa: B006
    shell: Annotated[str, typer.Option("--shell")] = "/bin/bash",
    lock_shell: Annotated[bool, typer.Option("--lock-shell")] = False,
    linger: Annotated[bool, typer.Option("--linger")] = False,
    ssh_key: Annotated[
        list[str], typer.Option("--ssh-key", help="authorized key (repeatable)")
    ] = [],  # noqa: B006
    with_profile: Annotated[
        list[str], typer.Option("--with-profile", help="bootstrap profile")
    ] = [],  # noqa: B006
    interactive: Annotated[bool, typer.Option("--interactive")] = False,
    apply_: Annotated[bool, typer.Option("--apply/--no-apply")] = True,
    adopt: Annotated[
        bool, typer.Option("--adopt", help="manage an existing unmanaged account")
    ] = False,
) -> None:
    """Create a managed user (interactive form when NAME omitted)."""
    try:
        if not name or interactive:
            user = run_form()
        else:
            user = merge_flags(
                name, ram=ram or None, cpu=cpu or None, disk=disk or None,
                tasks=tasks or None, privilege=_privilege(privilege),
                sudo_commands=tuple(sudo_cmd), shell=shell, lock_shell=lock_shell,
                linger=linger, ssh_keys=tuple(ssh_key), bootstrap_profiles=tuple(with_profile),
            )
    except AccountsError as exc:
        log.error(str(exc))
        raise typer.Exit(2) from exc
    users = load_registry()
    if user.name in users:
        log.error(f"{user.name}: already managed (use 'accounts edit')")
        raise typer.Exit(2)
    if user.name in users.invalid:
        log.error(f"{user.name}: users.toml already has an unusable entry of that name")
        raise typer.Exit(2)
    from devboost.exec.primitives import usermgmt as um
    ctx = _ctx()
    present = um.exists(ctx, user.name)
    if present and not adopt:
        log.error(f"{user.name}: account already exists; pass --adopt to manage it")
        raise typer.Exit(2)
    refuse_system_account(ctx, user.name, "adopt")
    users[user.name] = user
    _save_local(users)
    if apply_:
        prune_stale_sudoers(ctx)  # before this account can be given a recycled uid
    if apply_ and not apply_one(
        ctx,
        user,
        # An account that already existed may already be hostile: its profiles are
        # installed by a process that has become it. A fresh one keeps the older path.
        bootstrap=(lambda c, u: bs.bootstrap_user(c, u, root=settings.root, isolated=present))
        if user.bootstrap_profiles else None,
        check_sudo=True,  # a new account too: a rule elsewhere may name its uid or groups
    ):
        raise typer.Exit(1)
    log.ok(f"{user.name}: created")
    hint = provisioning_hint(user.bootstrap_profiles)
    if hint:
        log.info(f"↳ {hint}")


@app.command(hidden=True)
def bootstrap(
    name: str,
    root: Annotated[Path, typer.Option(help="repo root with profiles.toml")] = settings.root,
    force: Annotated[bool, typer.Option("--force")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Install a managed account's profiles as that account (root only).

    The step `devboost brain`, `devboost runner` and `accounts create` hand to root: it
    reads the account from the root-owned registry, never from its caller.
    """
    if os.geteuid() != 0:
        log.error("accounts bootstrap: run it as root")
        raise typer.Exit(2)
    user = _require(load_registry(), name)
    ctx = Ctx(os=osinfo.detect(), ex=RealExecutor(), force=force, dry_run=dry_run)
    try:
        bs.bootstrap_user(ctx, user, root=root, isolated=True, handed_over=True)
    except (DevbootError, OSError) as exc:
        log.error(f"{name}: {_said(exc)}")
        raise typer.Exit(1) from exc


@app.command(name="list")
def list_() -> None:
    """List managed users and their declared caps."""
    users = load_registry()
    table = Table("user", "enabled", "ram", "cpu", "tasks", "disk", "privilege")
    for u in users.values():
        table.add_row(u.name, str(u.enabled), u.ram or "-", u.cpu or "-",
                      str(u.tasks or "-"), u.disk or "-", u.privilege)
    for bad in users.invalid:
        table.add_row(repr(bad), "unusable", "-", "-", "-", "-", "-")
    Console().print(table)


@app.command()
def edit(name: str) -> None:
    """Edit a managed user via a prefilled form, then re-apply."""
    users = load_registry()
    try:
        updated = run_form(default=_require(users, name))
    except AccountsError as exc:  # what the form was given is not a usable row
        log.error(f"{name}: {_said(exc)}; nothing was changed")
        raise typer.Exit(2) from exc
    users[name] = updated
    _save_local(users)
    if not apply_one(_ctx(), updated):
        raise typer.Exit(1)
    log.ok(f"{name}: updated")


@app.command()
def disable(name: str) -> None:
    """Lock a managed user (reversible)."""
    users = load_registry()
    disabled = _with_enabled(_require(users, name), False)
    users[name] = disabled
    _save_local(users)
    try:
        reconcile.disable_user(_ctx(), disabled)
    except AccountsError as exc:
        log.error(f"{name}: {_said(exc)}")
        raise typer.Exit(1) from exc
    log.ok(f"{name}: disabled")


@app.command()
def enable(name: str) -> None:
    """Unlock + re-apply a managed user."""
    users = load_registry()
    user = _with_enabled(_require(users, name), True)
    users[name] = user
    _save_local(users)
    try:
        reconcile.enable_user(_ctx(), user)
    except AccountsError as exc:
        log.error(f"{name}: {_said(exc)}")
        raise typer.Exit(1) from exc
    log.ok(f"{name}: enabled")


@app.command()
def passwd(name: str) -> None:
    """Set/reset a managed user's login password (prompted; never stored in config).

    Run as root (e.g. `sudo devboost accounts passwd NAME`) — chpasswd needs privilege,
    and you can't reset the password of an account whose sudo you're locked out of.
    """
    _require(load_registry(), name)
    pw = getpass.getpass(f"New password for {name}: ")
    if not pw:
        log.error("empty password — aborted")
        raise typer.Exit(1)
    if pw != getpass.getpass("Confirm password: "):
        log.error("passwords do not match — aborted")
        raise typer.Exit(1)
    from devboost.exec.primitives import usermgmt as um

    um.set_password(_ctx(), name, pw)
    log.ok(f"{name}: password updated")


@app.command()
def delete(
    name: str,
    purge: Annotated[
        bool, typer.Option("--purge", help="also sweep orphaned UID-owned files")
    ] = False,
) -> None:
    """Delete a managed user and tear down all its artifacts."""
    users = load_registry()
    if name in users.invalid:
        # An entry that could not be read: tear down by its name when the name is
        # usable; a refused name is never handed to userdel, pkill or rm.
        stale = teardown_user(name, users.invalid[name][0])
        if stale is None:
            users.invalid.pop(name)
            _save_local(users)
            log.warn(
                f"{name!r}: entry removed from {users_path()}; no account was touched, "
                "because that name is never passed to a system tool"
            )
            return
        user = stale
    else:
        user = _require(users, name)
    ctx = _ctx()
    refuse_system_account(ctx, user.name, "delete")
    try:
        reconcile.delete_user(ctx, user, purge=purge)
    except AccountsError as exc:
        # Still listed. Before `userdel` the account is locked and without the sudo
        # dev-boost gave it; after it, only what was set for its uid is left. Either
        # way the next `accounts delete` finishes the job.
        log.error(f"{name}: delete did not finish, and it is still managed — {_said(exc)}")
        raise typer.Exit(1) from exc
    users.pop(name, None)
    users.invalid.pop(name, None)
    _save_local(users)
    log.ok(f"{name}: deleted")


@app.command()
def apply(name: Annotated[str, typer.Argument(help="user (blank = all)")] = "") -> None:
    """Reconcile all managed users, or one."""
    users = load_registry()
    ctx = _ctx()
    prune_stale_sudoers(ctx)
    targets = [_require(users, name)] if name else list(users.values())
    # Every user is applied, whatever happened to the one before; failures are reported
    # per user and make the exit code non-zero at the end.
    failed = [u.name for u in targets if not apply_one(ctx, u)]
    if not name:
        failed += [repr(bad) for bad in users.invalid]  # reported by load_registry
    if failed:
        log.error(f"{len(failed)} user(s) not applied: {', '.join(failed)}")
        raise typer.Exit(1)
    log.ok(f"applied {len(targets)} user(s)")


def prune_stale_sudoers(ctx: Ctx) -> None:
    """Remove, and name, every dev-boost sudoers file whose uid is no longer its
    account's. Run before any account is created or applied: a new account can be
    given the uid such a file still grants sudo to."""
    from devboost.exec.primitives import usermgmt as um

    for stale in um.prune_stale_sudoers(ctx):
        log.warn(
            f"{stale}: removed its sudoers file — the uid in it is no longer {stale}'s, "
            "so it would have given sudo to whoever has that uid now"
        )


def apply_one(
    ctx: Ctx,
    user: ManagedUser,
    *,
    bootstrap: reconcile.Bootstrap | None = None,
    drop_groups: tuple[str, ...] = (),
    check_sudo: bool = False,
    widen: bool = True,
) -> bool:
    """Apply one user; a failed step is reported for that user, never raised.

    Every failure a step can end in: dev-boost's own errors (``AccountsError``,
    ``ConfigError``, ``InstallError``) and the system's (``OSError``). The next user
    still runs.
    """
    try:
        reconcile.apply_user(
            ctx, user, bootstrap=bootstrap, drop_groups=drop_groups, check_sudo=check_sudo,
            widen=widen,
        )
    except (DevbootError, OSError) as exc:
        log.error(f"{user.name}: {_said(exc)}")
        return False
    return True


def _said(exc: Exception) -> str:
    """An error's text for one of root's own lines. It can quote what a command of the
    account printed, and an OSError names a path the account may have chosen."""
    return log.printable(str(exc), one_line=True)


def _privilege(value: str) -> Privilege:
    if value not in ("none", "full", "nopasswd", "allowlist"):
        log.error(f"invalid privilege {value!r}")
        raise typer.Exit(2)
    return value  # type: ignore[return-value]


def _require(users: Users, name: str) -> ManagedUser:
    if name in users.invalid:
        log.error(f"{name!r}: its users.toml entry is not usable ({users.invalid[name][1]})")
        raise typer.Exit(2)
    if name not in users:
        log.error(f"{name}: not managed")
        raise typer.Exit(2)
    return users[name]


def refuse_system_account(ctx: Ctx, name: str, verb: str) -> None:
    from devboost.exec.primitives import usermgmt as um

    why = um.system_account_reason(ctx, name)
    if why:
        log.error(
            f"{name}: refusing to {verb} a system account ({why}); dev-boost manages "
            "regular users only"
        )
        raise typer.Exit(2)


def _with_enabled(u: ManagedUser, enabled: bool) -> ManagedUser:
    return replace(u, enabled=enabled)
