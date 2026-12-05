"""`devboost runner`: set a Linux machine up as a runner, in one command.

What the machine needs (multi-user Nix, Docker, the BFQ disk scheduler, Tailscale) and a
dedicated, capped, sudo-less account that runs the jobs. The machine may already host
live services, so each machine-level step (``devboost.runnerhost``) installs only what is
absent and reports the rest; a second run changes nothing.

The account will run code its owner did not write, so this command is strict about
order: every value from the command line is checked before the first system call, the
refusals come before anything is saved, and what root takes away from the account
(sudo, the docker group) is taken away before anything runs as the account. A step that
fails does not stop the steps that do not need it: the readiness table at the end says
what is ready and what is still the owner's to do.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import socket
import sys
from collections.abc import Callable, Collection
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

import typer
from pydantic import ValidationError

from devboost.accounts import bootstrap as bs
from devboost.accounts import isolated as iso
from devboost.accounts import reconcile
from devboost.accounts.config import AccountsError, ManagedUser, Privilege, UserRow
from devboost.accounts.form import merge_flags
from devboost.cli.accounts import (
    apply_one,
    load_registry,
    prune_stale_sudoers,
    refuse_system_account,
)
from devboost.cli.brain import default_ssh_keys
from devboost.core import log, osinfo
from devboost.core.errors import DevbootError
from devboost.exec import invoker
from devboost.exec.executor import (
    RealExecutor,
    RootExecutor,
    account_name_problem,
    system_scoped,
)
from devboost.exec.invoker import UnknownInvoker
from devboost.exec.primitives import pkg
from devboost.exec.primitives import usermgmt as um
from devboost.model import Ctx
from devboost.runnerhost import Step, bfq, docker, gitkey, nix, tailscale

PROFILE = "runner"
#: The readiness table's rows, in the order they are printed.
ITEMS = (
    "nix", "docker", "io-scheduler", "tailscale", "account", "login", "git-key", "nix-trusted"
)
#: Docker's data root. Its default place: asking the daemon (`docker info`) would start a
#: socket-activated engine, which this command never does to a Docker it did not install.
DOCKER_ROOT = "/var/lib/docker"
#: A DNS name: what may be printed as this machine's name in the owner's next command.
_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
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


class _Report:
    """What each step ended as, and whether any step this run tried failed."""

    def __init__(self) -> None:
        self.rows: dict[str, Step] = {}
        self.failed = False

    def add(self, step: Step) -> Step:
        self.rows[step.name] = step
        return step

    def run(self, name: str, step: Callable[[], Step]) -> Step:
        """Run one step. One that raises becomes its row and the run goes on: the
        errors ``apply_one`` reports for an account, for the same reason."""
        try:
            return self.add(step())
        except (DevbootError, OSError) as exc:
            self.failed = True
            return self.add(
                Step(name, "needed", f"failed: {log.printable(str(exc), one_line=True)}")
            )

    def ok(self, name: str) -> bool:
        return self.rows[name].state in ("ready", "installed")

    def lines(self) -> list[str]:
        out: list[str] = []
        for name in ITEMS:
            step = self.rows.get(name)
            if step is None:
                continue
            detail = f" ({step.detail})" if step.detail else ""
            if step.state == "needed":
                out.append(f"  {name}: still needed: {step.detail}")
                if step.fix:  # never an empty command
                    out.append(f"      {step.fix}")
            elif step.state == "installed":
                out.append(f"  {name}: ready (set up now{': ' + step.detail if detail else ''})")
            elif step.state == "ready":
                out.append(f"  {name}: ready{detail}")
            else:
                out.append(f"  {name}: {step.state.replace('-', ' ')}{detail}")
        return out


def scheduler_paths(
    user: ManagedUser, *, home: bool, docker: bool
) -> tuple[list[str], list[str]]:
    """(the paths whose disks get the scheduler, why one was left out).

    Never a path inside the account's home, which the account controls: the directory
    that holds the home, as root resolves it. It is given only when every directory and
    link on the way is root's (``iso.chain_problem``), so its real path is root's too.
    """
    paths: list[str] = []
    notes: list[str] = []
    if home:
        try:
            where = pwd.getpwnam(user.name).pw_dir
        except KeyError:  # not created yet (a dry run): where it will be made
            where = reconcile.home_of(user)
        parent = os.path.dirname(where)
        problem = (
            iso.chain_problem(parent) if os.path.isabs(where)
            else f"its passwd home {where!r} is not an absolute path"
        )
        if problem is None:
            paths.append(os.path.realpath(parent))
        else:
            notes.append(
                f"the disk under {user.name}'s home was not looked at: "
                f"{log.printable(problem, one_line=True)}"
            )
    if docker and os.path.lexists(DOCKER_ROOT):
        paths.append(DOCKER_ROOT)
    return paths, notes


def _scheduler(
    ctx: Ctx, user: ManagedUser, *, home: bool, docker: bool, more: tuple[str, ...] = ()
) -> Step:
    paths, notes = scheduler_paths(user, home=home, docker=docker)
    step = bfq.ensure(ctx, paths)
    notes = [*more, *notes]
    if not notes:
        return step
    # A disk that was not looked at is not "ready", whatever the others are.
    return replace(step, state="needed", detail="; ".join([*notes, step.detail]))


def _login(ctx: Ctx, user: ManagedUser) -> Step:
    """Who can log in to the account: a key of the owner's, or Tailscale SSH."""
    keys = len(user.ssh_authorized_keys)
    if keys:
        return Step("login", "ready", f"{keys} authorized key{'s' if keys > 1 else ''}")
    if tailscale.ssh_ready(ctx):
        return Step("login", "ready", "Tailscale SSH")
    why = {
        "on": "Tailscale is not running (its SSH is turned on)",
        "off": "Tailscale SSH is off",
        "unknown": "whether Tailscale SSH is on is unknown",
    }[tailscale.ssh_state(ctx)]
    return Step(
        "login", "needed", f"{user.name} has no authorized key and {why}",
        f'sudo devboost runner --name {user.name} --ssh-key "$(cat ~/.ssh/id_ed25519.pub)"',
    )


def _host_name(ctx: Ctx) -> str:
    """This machine's name for the owner's `runners add`: its Tailscale DNS name while
    Tailscale is running, else its hostname. For the terminal only; never stored."""
    ex = system_scoped(ctx.ex)
    cli = next((p for p in tailscale.CLI_BINS if Path(p).exists()), "") or (
        "tailscale" if ex.which("tailscale") else ""
    )
    if cli:
        res = ex.run([cli, "status", "--json"])
        try:
            status = json.loads(res.stdout) if res.ok else None
        except ValueError:
            status = None
        if isinstance(status, dict) and status.get("BackendState") == "Running":
            me = status.get("Self")
            name = me.get("DNSName") if isinstance(me, dict) else None
            if isinstance(name, str) and _HOST.fullmatch(name.rstrip(".")):
                return name.rstrip(".")
    name = socket.gethostname()
    return name if _HOST.fullmatch(name) else "<this-host>"


def _account(
    ctx: Ctx, user: ManagedUser, *, containers: str, docker_ok: bool, root: Path
) -> tuple[Step, set[str]]:
    """Create or converge the account; (its row, its groups). Raises when it could not."""
    name = user.name
    prune_stale_sudoers(ctx)  # before this account can be given a recycled uid
    # What the account loses (sudo, the admin groups, the docker group) it loses in
    # apply_user, before anything runs as it; apply_user says what it really removed,
    # and on every run what sudo rights the account has from elsewhere.
    if not apply_one(
        ctx, user, bootstrap=lambda c, u: bootstrap(c, u, root=root),
        drop_groups=("docker",) if containers == "none" else (), check_sudo=True,
    ):
        raise AccountsError(f"{name} could not be created or updated (the error is above)")
    groups = um.groups_of(ctx, name)
    if not user.enabled:
        return Step(
            "account", "needed", f"{name} is disabled and stays disabled",
            f"sudo devboost accounts enable {name}",
        ), groups
    if containers == "root-daemon" and not docker_ok:
        log.warn(
            f"runner: {name} was not added to the docker group: Docker is not ready on "
            "this machine (see below). Run this command again once it is."
        )
    elif containers == "root-daemon":
        if "docker" not in groups:  # a second run changes nothing
            if not ctx.ex.run(["usermod", "-aG", "docker", name], sudo=True).ok:
                raise AccountsError(f"could not add {name} to the docker group")
            groups.add("docker")
        log.warn(
            f"runner: {name} is in the docker group. That is root on this machine in practice."
        )
    return Step("account", "ready", name), groups


def _restage(ctx: Ctx) -> None:
    """Run this same command from the root-owned copy of the binary, when this process
    is the frozen binary from somewhere else (an admin's ~/.local/bin).

    Every step after this then runs from a file only root can replace: the git key step
    and the account's bootstrap start a child that becomes the account, and refuse to
    from anything else. The same staging call and executor as the bootstrap's own
    hand-over (``bootstrap._hand_to_root``), with this run's own arguments, in the
    caller's directory (a relative ``--root`` still means the same).
    """
    if getattr(sys, "_MEIPASS", None) is None or iso.runs_staged():
        return
    ex = RootExecutor(ctx.ex)
    try:
        staged = iso.stage_binary(ex)
    except AccountsError as exc:
        log.error(f"runner: {log.printable(str(exc), one_line=True)}. Nothing was changed.")
        raise typer.Exit(1) from None
    # A system-scoped command starts in / unless told otherwise.
    again = ex.run([str(staged), *sys.argv[1:]], interactive=True, cwd=Path.cwd())
    raise typer.Exit(again.code)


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
    """Set this machine up as a runner with the account *name*. Empty or 0 means "flag
    not given"."""
    # 1) the values, before any system call.
    tier = _check_values(
        name=name, ram=ram, cpu=cpu, disk=disk, tasks=tasks, ssh_keys=ssh_keys,
        containers=containers, privilege=privilege, sudo_commands=sudo_commands,
    )
    applying = apply and not dry_run
    if applying and os.geteuid() != 0:
        # Said before anything is read or saved: the machine-level steps, the account,
        # its caps and its sudo rights are root's to set, and its profile is installed
        # by a process that drops from root to the account.
        _refuse("runner: run it as root (`sudo devboost runner`)")

    # 2) the refusals, before anything is saved. Only reads from here to the save.
    try:
        admin = invoker.run_user_name()
    except UnknownInvoker:
        admin = ""  # sudo names a uid nobody has: no account is that one
    if name == admin:
        _refuse(
            f"runner: {name} is the account you are running this as. A runner account "
            "must never be the one that owns your files and the installed devboost. Pick "
            "another --name. Nothing was changed."
        )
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
        # It may be somebody's daily user: taking it over is never suggested here.
        _refuse(
            f"runner: {name} already exists on this machine and is not managed by "
            "dev-boost. It was left untouched. Pick another --name."
        )
    if applying:
        # From here every package install, by this process and by the ones it starts
        # (the staged copy, the account's bootstrap), restarts no running service.
        os.environ[pkg.KEEP_SERVICES_VAR] = "1"
        _restage(ctx)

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
    if adopting:
        log.warn(
            f"runner: taking over {name}: its sudo and docker rights will be set to what "
            f"you ask for here (privilege {user.privilege}, containers {containers})"
        )
    report = _Report()
    with_docker = containers == "root-daemon"

    def docker_step() -> Step:
        if not with_docker:
            return report.add(Step("docker", "skipped", "--containers none"))
        return report.run("docker", lambda: docker.ensure(ctx))

    if dry_run:
        # The recipe, then what each machine-level step finds: its own dry run.
        _print_recipe(user, containers, module_order())
        report.run("nix", lambda: nix.ensure(ctx))
        docker_step()
        report.run(
            "io-scheduler", lambda: _scheduler(ctx, user, home=True, docker=with_docker)
        )
        report.run("git-key", lambda: gitkey.ensure(ctx, name)[0])
        report.run("tailscale", lambda: tailscale.ensure(ctx))
        report.run("login", lambda: _login(ctx, user))
        typer.echo(
            "\n".join(["this machine (nothing is installed in a dry run):", *report.lines()])
        )
        if report.failed:
            raise typer.Exit(1)
        return
    if not apply:
        # 4a) --no-apply: the recipe is saved; nothing is installed, at any level.
        users[name] = user
        reconcile.save(ctx, users)
        log.info(
            f"runner: {name} saved, nothing applied or installed. Run devboost runner "
            "again without --no-apply to set the machine up."
        )
        return

    # 4) what the machine needs first, then the account, then what needs the account.
    # Tailscale is last: its sign-in can wait for the owner.
    report.run("nix", lambda: nix.ensure(ctx))
    docker_step()
    users[name] = user
    reconcile.save(ctx, users)
    if user.privilege != "none":
        log.warn(f"runner: {name} has sudo ({user.privilege}). A runner account does not need it.")
    groups: set[str] = set()
    made = False  # the account is there and applied, enabled or not

    def account() -> Step:
        nonlocal groups, made
        step, groups = _account(
            ctx, user, containers=containers, root=root,
            docker_ok=with_docker and report.ok("docker"),
        )
        made = True
        return step

    report.run("account", account)
    usable = report.ok("account")
    no_account = () if made else (f"the disk under {name}'s home was not looked at: no account",)
    report.run(
        "io-scheduler",
        lambda: _scheduler(ctx, user, home=made, docker=with_docker, more=no_account),
    )
    key = ""

    def git_key() -> Step:
        nonlocal key
        step, key = gitkey.ensure(ctx, name)
        return step

    def trusted() -> Step:
        problem = nix.trusted_problem(ctx, name, groups)
        if problem:
            return Step("nix-trusted", "needed", problem)
        return Step("nix-trusted", "ready", f"{name} is not a Nix trusted user")

    if usable:
        report.run("git-key", git_key)
    else:
        why = "the account is disabled" if made else "the account step failed"
        report.add(Step("git-key", "needed", f"no key was made: {why}"))
    if made:
        report.run("nix-trusted", trusted)
    else:
        report.add(Step("nix-trusted", "needed", "not checked: the account step failed"))
    report.run("tailscale", lambda: tailscale.ensure(ctx))
    if made:
        report.run("login", lambda: _login(ctx, user))
    else:
        report.add(Step("login", "needed", "the account step failed"))

    # 5) what is ready, what is still the owner's, and the owner's next commands. Echoed,
    # not logged: this machine's name goes to the terminal and nowhere else.
    out = [f"runner: this machine, for the account {name}:", *report.lines()]
    if key:
        out += [
            f"git access for {name}: add this public key where {name} should read from, "
            "only as a read-only deploy key, one per project.",
            f"  {key}",
            f"  Never add it to your own account: the key belongs to {name}, which runs "
            "code you did not write.",
        ]
    if usable:
        out += [
            "next, on your own machine:",
            f"  runners add <name> {name}@{_host_name(ctx)}",
            "  runners doctor <name>",
        ]
    typer.echo("\n".join(out))
    if usable:
        log.info(
            f"sign in to each agent CLI as {name} yourself (claude auth login; "
            "codex login --device-auth): this command never signs in for you"
        )
        log.info(f"review {name}'s caps for this machine: devboost accounts edit {name}")
    if report.failed:
        raise typer.Exit(1)
