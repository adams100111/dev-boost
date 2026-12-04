"""`devboost runner`: a dedicated, capped, sudo-less account that runs jobs.

The account will run code its owner did not write, so this command is strict about
order: every value from the command line is checked before the first system call, the
two refusals come before anything is saved, and what root takes away from the account
(sudo, the docker group) is taken away before anything runs as the account.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection
from pathlib import Path
from typing import NoReturn

import typer
from pydantic import ValidationError

from devboost.accounts import bootstrap as bs
from devboost.accounts import reconcile
from devboost.accounts.config import ManagedUser, Privilege, UserRow
from devboost.accounts.form import merge_flags
from devboost.cli.accounts import (
    apply_one,
    load_registry,
    prune_stale_sudoers,
    refuse_system_account,
)
from devboost.cli.brain import default_ssh_keys
from devboost.core import log, osinfo
from devboost.exec.executor import RealExecutor, account_name_problem
from devboost.exec.invoker import UnknownInvoker
from devboost.exec.primitives import usermgmt as um
from devboost.model import Ctx

PROFILE = "runner"
CONTAINER_MODES = ("none", "root-daemon")
PRIVILEGES: tuple[Privilege, ...] = ("none", "full", "nopasswd", "allowlist")
DEFAULT_TASKS = 4096
_KB_PER_GB = 1024 * 1024


def default_caps(mem_total_kb: int, cpus: int) -> tuple[str, str]:
    """(ram, cpu) for a runner account: 60% of memory in whole GB, all cores but one."""
    ram_gb = max(2, mem_total_kb * 6 // (10 * _KB_PER_GB))
    return f"{ram_gb}G", f"{max(1, cpus - 1) * 100}%"


def machine_size() -> tuple[int, int]:
    """(memory in kB, CPU count) of this machine."""
    mem_kb = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 1024
    return mem_kb, os.cpu_count() or 1


def runner_user(
    *,
    name: str,
    ssh_keys: tuple[str, ...],
    ram: str | None,
    cpu: str | None,
    disk: str | None,
    tasks: int | None,
    privilege: Privilege,
    sudo_commands: tuple[str, ...] = (),
    enabled: bool = True,
) -> ManagedUser:
    """The runner recipe: a capped user that bootstraps the `runner` profile."""
    return merge_flags(
        name,
        ram=ram,
        cpu=cpu,
        disk=disk,
        tasks=tasks,
        privilege=privilege,
        sudo_commands=sudo_commands if privilege == "allowlist" else (),
        shell="/bin/bash",
        lock_shell=False,
        linger=True,  # jobs started over SSH keep running without an open login
        ssh_keys=ssh_keys,
        bootstrap_profiles=(PROFILE,),
        enabled=enabled,
    )


def bootstrap(ctx: Ctx, user: ManagedUser, *, root: Path) -> None:
    """Install the account's profile. The one call that requests the bootstrap mode."""
    bs.bootstrap_user(ctx, user, root=root, isolated=True)


def _ctx(force: bool, dry_run: bool) -> Ctx:
    return Ctx(os=osinfo.detect(), ex=RealExecutor(), force=force, dry_run=dry_run)


def _refuse(message: str) -> NoReturn:
    log.error(message)
    raise typer.Exit(2)


def _own_keys(managed: Collection[str]) -> tuple[str, ...]:
    """The admin's own public keys, for a run that was given none."""
    try:
        return default_ssh_keys(managed=managed)
    except UnknownInvoker as exc:
        _refuse(f"runner: {exc}. Pass --ssh-key to choose the key that may log in")


def _check_values(
    *, name: str, ram: str, cpu: str, disk: str, tasks: int, ssh_keys: tuple[str, ...],
    containers: str, privilege: str, sudo_commands: tuple[str, ...],
) -> Privilege:
    """Refuse a bad flag value. Pure: no command runs and no file is read."""
    problem = account_name_problem(name)
    if problem:
        _refuse(f"runner: invalid --name {name!r} ({problem})")
    if containers == "rootless":
        _refuse(
            "runner: --containers rootless is not built yet (design D7, milestone M4). "
            "Use none or root-daemon."
        )
    if containers not in CONTAINER_MODES:
        _refuse(
            f"runner: invalid --containers {containers!r}; allowed: "
            f"{', '.join(CONTAINER_MODES)}"
        )
    allowed = next((p for p in PRIVILEGES if p == privilege), None)
    if allowed is None:
        _refuse(
            f"runner: invalid --privilege {privilege!r}; allowed: {', '.join(PRIVILEGES)}"
        )
    for key in ssh_keys:
        # One key is one authorized_keys line.
        if not key.strip() or not key.isprintable():
            _refuse("runner: invalid --ssh-key: one public key on one line, as in a .pub file")
    try:
        # The rules users.toml is read with, so what is saved can be loaded again.
        UserRow(
            ram=ram or None, cpu=cpu or None, disk=disk or None, tasks=tasks or None,
            sudo_commands=list(sudo_commands),
        )
    except ValidationError as exc:
        _refuse(
            "runner: "
            + "; ".join(
                f"--{'sudo-cmd' if err['loc'][0] == 'sudo_commands' else err['loc'][0]}: "
                f"{err['msg']}"
                for err in exc.errors()
            )
        )
    if sudo_commands and allowed != "allowlist":
        _refuse("runner: --sudo-cmd is only for --privilege allowlist")
    return allowed


def _print_recipe(user: ManagedUser, containers: str, order: list[str]) -> None:
    sudo = "" if user.privilege == "none" else "  (sudo: a runner account does not need it)"
    docker = (
        "  (joins the docker group: root on this machine in practice)"
        if containers == "root-daemon" else ""
    )
    lines = [
        "runner account (dry run: nothing is saved or changed)",
        f"  name: {user.name}",
        f"  ram: {user.ram or 'no cap'}",
        f"  cpu: {user.cpu or 'no cap'}",
        f"  tasks: {user.tasks or 'no cap'}",
        f"  disk: {user.disk or 'no quota'}",
        f"  privilege: {user.privilege}{sudo}",
        f"  containers: {containers}{docker}",
        f"  ssh keys: {len(user.ssh_authorized_keys)}",
        f"  enabled: {'yes' if user.enabled else 'no'}",
        f"profile {PROFILE}, installed as {user.name}, in this order:",
        *(f"  {module}" for module in order),
    ]
    typer.echo("\n".join(lines))


def provision(
    *,
    name: str,
    ram: str,
    cpu: str,
    disk: str,
    tasks: int,
    ssh_keys: tuple[str, ...],
    containers: str,
    privilege: str,
    sudo_commands: tuple[str, ...] = (),
    adopt: bool,
    dry_run: bool,
    force: bool,
    apply: bool,
    root: Path,
    module_order: Callable[[], list[str]],
) -> None:
    """Create or converge the runner account *name*. Empty or 0 means "flag not given"."""
    # 1) the values, before any system call.
    tier = _check_values(
        name=name, ram=ram, cpu=cpu, disk=disk, tasks=tasks, ssh_keys=ssh_keys,
        containers=containers, privilege=privilege, sudo_commands=sudo_commands,
    )
    if apply and not dry_run and os.geteuid() != 0:
        # Said before anything is read or saved: the account, its caps and its sudo
        # rights are root's to set, and its profile is installed by a process that drops
        # from root to the account.
        _refuse("runner: run it as root (`sudo devboost runner`)")

    # 2) the refusals, before anything is saved. Only reads from here to the save.
    ctx = _ctx(force, dry_run)
    users = load_registry()
    if name in users.invalid:
        _refuse(
            f"runner: users.toml already has an unusable entry named {name}. "
            "Nothing was changed."
        )
    stored = users.get(name)
    if stored is not None and stored.bootstrap_profiles != (PROFILE,):
        _refuse(
            f"runner: {name} is already a managed account for something else. "
            "Nothing was changed."
        )
    if tier == "allowlist" and not (sudo_commands or (stored and stored.sudo_commands)):
        _refuse(
            "runner: --privilege allowlist needs at least one --sudo-cmd /absolute/path "
            "(repeat the flag for more)"
        )
    refuse_system_account(ctx, name, "use")
    present = um.exists(ctx, name)
    adopting = stored is None and present
    if adopting and not adopt:
        _refuse(
            f"runner: {name} already exists on this machine and is not managed by "
            "dev-boost. Nothing was changed. Use another --name, or pass --adopt to take "
            "it over (its sudo and docker rights will be set to what you ask for here)."
        )
    if containers == "root-daemon" and not ctx.ex.which("dockerd"):
        _refuse(
            "runner: --containers root-daemon needs Docker installed on this machine "
            "first (devboost install docker)"
        )

    # 3) the recipe. On a re-run a flag that was not given keeps the stored value, so
    # caps the owner lowered with `accounts edit` are never raised back to the defaults.
    if stored is None:
        default_ram, default_cpu = default_caps(*machine_size())
        user = runner_user(
            name=name, ssh_keys=ssh_keys or _own_keys(users.names()),
            ram=ram or default_ram, cpu=cpu or default_cpu, disk=disk or None,
            tasks=tasks or DEFAULT_TASKS, privilege=tier, sudo_commands=sudo_commands,
        )
    else:
        user = runner_user(
            # No key given: the stored keys stay. The admin's own keys are looked for
            # only when the account has none at all.
            name=name,
            ssh_keys=ssh_keys or stored.ssh_authorized_keys or _own_keys(users.names()),
            ram=ram or stored.ram, cpu=cpu or stored.cpu, disk=disk or stored.disk,
            tasks=tasks or stored.tasks, privilege=tier,
            sudo_commands=sudo_commands or stored.sudo_commands, enabled=stored.enabled,
        )
        changed = [
            f"{field} {getattr(stored, field) or 'none'} -> {getattr(user, field) or 'none'}"
            for field in ("ram", "cpu", "tasks", "disk", "privilege")
            if getattr(stored, field) != getattr(user, field)
        ]
        if changed:
            log.info(f"runner: {name} changes: {', '.join(changed)}")
    if not user.ssh_authorized_keys:
        log.warn(
            f"runner: no --ssh-key given and no ~/.ssh/*.pub found: nobody can log in to "
            f"{name} until a key is added (sudo devboost runner --name {name} "
            '--ssh-key "$(cat ~/.ssh/id_ed25519.pub)")'
        )
    if adopting:
        log.warn(
            f"runner: taking over {name}: its sudo and docker rights will be set to what "
            f"you ask for here (privilege {user.privilege}, containers {containers})"
        )
    if dry_run:
        _print_recipe(user, containers, module_order())
        return

    # 4) save, then apply.
    users[name] = user
    reconcile.save(ctx, users)
    if user.privilege != "none":
        log.warn(f"runner: {name} has sudo ({user.privilege}). A runner account does not need it.")
    if not apply:
        log.info(
            f"runner: {name} saved, nothing applied. Run devboost runner again without "
            "--no-apply to create it."
        )
        return
    prune_stale_sudoers(ctx)  # before this account can be given a recycled uid
    # What the account loses (sudo, the admin groups, the docker group) it loses in
    # apply_user, before anything runs as it; apply_user says what it really removed,
    # and on every run what sudo rights the account has from elsewhere.
    if not apply_one(
        ctx, user, bootstrap=lambda c, u: bootstrap(c, u, root=root),
        drop_groups=("docker",) if containers == "none" else (), check_sudo=True,
    ):
        raise typer.Exit(1)
    if not user.enabled:
        log.warn(
            f"runner: {name} is disabled and stays disabled (devboost accounts enable {name})"
        )
        return
    if containers == "root-daemon":
        if not ctx.ex.run(["usermod", "-aG", "docker", name], sudo=True).ok:
            log.error(f"runner: could not add {name} to the docker group")
            raise typer.Exit(1)
        log.warn(
            f"runner: {name} is in the docker group. That is root on this machine in practice."
        )
    log.info(
        f"next, as the owner: 1) sign in to each agent CLI as {name} (claude auth login; "
        f"codex login --device-auth)  2) give {name} git access to your projects  3) on "
        f"your own machine: runners add <runner-name> {name}@<this-host>"
    )
    log.info(f"review {name}'s caps for this machine: devboost accounts edit {name}")
