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
import stat
import sys
import tempfile
from collections.abc import Callable, Collection
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

import typer
from pydantic import ValidationError

from devboost.accounts import bootstrap as bs
from devboost.accounts import isolated as iso
from devboost.accounts import reconcile
from devboost.accounts.config import (
    AccountsError,
    Containers,
    ManagedUser,
    Privilege,
    UserRow,
)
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
from devboost.core.settings import settings
from devboost.exec import invoker
from devboost.exec.executor import (
    RealExecutor,
    RootExecutor,
    _system_env,
    account_name_problem,
    drop_unsafe_temp_env,
)
from devboost.exec.invoker import UnknownInvoker
from devboost.exec.primitives import pkg
from devboost.exec.primitives import usermgmt as um
from devboost.exec.resources import SAFE_CWD
from devboost.model import Ctx
from devboost.runnerhost import Step, bfq, docker, gitkey, nix, tailscale

PROFILE = "runner"
#: The readiness table's rows, in the order they are printed.
ITEMS = (
    "nix", "docker", "io-scheduler", "tailscale", "account", "login", "git-key", "nix-trusted"
)
#: Docker's data root, when its settings file names no other. The file is read, never
#: the daemon: asking it (`docker info`) would start a socket-activated engine, which
#: this command never does to a Docker it did not install.
DOCKER_ROOT = "/var/lib/docker"
DOCKER_CONF = "/etc/docker/daemon.json"
#: The most of Docker's settings file that is read; a real one is a few hundred bytes.
_CONF_CAP = 64 * 1024
#: A DNS name: what may be printed as this machine's name in the owner's next command.
_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
CONTAINER_MODES: tuple[Containers, ...] = ("none", "root-daemon")
#: Set for the root-owned copy this command hands over to. A process that has it and is
#: not that copy stops: it never hands over a second time.
STAGED_VAR = "DEVBOOST_RUNNER_STAGED"
#: The longest detail or command a table row shows.
_ROW_LIMIT = 2000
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
    containers: Containers | None = None,
) -> ManagedUser:
    """The runner recipe for a new account: a capped user that bootstraps the `runner`
    profile. An account that is already managed keeps its own row (``provision``)."""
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
        containers=containers,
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


_SUDO_CMD_ONLY = "runner: --sudo-cmd is only for --privilege allowlist"


def _check_values(
    *, name: str, ram: str, cpu: str, disk: str, tasks: int, ssh_keys: tuple[str, ...],
    containers: str, privilege: str, sudo_commands: tuple[str, ...],
) -> tuple[Privilege | None, Containers | None]:
    """Refuse a bad flag value; (the sudo tier, the containers mode) as typed, None for
    a flag that was not given. Pure: no command runs and no file is read."""
    problem = account_name_problem(name)
    if problem:
        _refuse(f"runner: invalid --name {name!r} ({problem})")
    if containers == "rootless":
        _refuse(
            "runner: --containers rootless is not built yet (design D7, milestone M4). "
            "Use none or root-daemon."
        )
    mode = next((m for m in CONTAINER_MODES if m == containers), None)
    if containers and mode is None:
        _refuse(
            f"runner: invalid --containers {containers!r}; allowed: "
            f"{', '.join(CONTAINER_MODES)}"
        )
    allowed = next((p for p in PRIVILEGES if p == privilege), None)
    if privilege and allowed is None:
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
    if sudo_commands and allowed not in (None, "allowlist"):
        _refuse(_SUDO_CMD_ONLY)
    return allowed, mode


def _clean(text: str) -> str:
    """*text* of a step as one line of a table row: what acts on a terminal instead of
    printing (control characters, the direction overrides) becomes ``?``, and the
    length is capped (``log.printable``)."""
    return log.printable(text, limit=_ROW_LIMIT, one_line=True)


class _Report:
    """What each step ended as, and whether any step this run tried failed."""

    def __init__(self) -> None:
        self.rows: dict[str, Step] = {}
        self.failed = False

    def add(self, step: Step) -> Step:
        self.rows[step.name] = step
        self.failed = self.failed or step.failed
        return step

    def run(self, name: str, step: Callable[[], Step]) -> Step:
        """Run one step. One that raises becomes its row and the run goes on: the
        errors ``apply_one`` reports for an account, for the same reason."""
        try:
            return self.add(step())
        except (DevbootError, OSError) as exc:
            return self.add(Step(name, "needed", f"failed: {exc}", failed=True))

    def ok(self, name: str) -> bool:
        return self.rows[name].state in ("ready", "installed")

    def lines(self) -> list[str]:
        out: list[str] = []
        for name in ITEMS:
            step = self.rows.get(name)
            if step is None:
                continue
            # The one place a step's words reach the terminal, so the one place they
            # are cleaned: a step may quote a file, a command or an account.
            shown, fix = _clean(step.detail), _clean(step.fix)
            detail = f" ({shown})" if shown else ""
            if step.state == "needed":
                out.append(f"  {name}: still needed: {shown}")
                if fix:  # never an empty command
                    out.append(f"      {fix}")
            elif step.state == "installed":
                out.append(f"  {name}: ready (set up now{': ' + shown if detail else ''})")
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
    if docker:
        where, why = docker_root()
        if why:
            notes.append(why)
        if not os.path.lexists(where):
            pass  # no Docker data yet: nothing of it is on a disk
        elif os.path.realpath(where) == where:
            paths.append(where)
        else:
            # Through a link (a data root moved to another disk): its real place, only
            # when nobody but root could have put the link or a directory on the way.
            problem = iso.chain_problem(where)
            if problem is None:
                paths.append(os.path.realpath(where))
            else:
                notes.append(
                    f"the disk under Docker's data ({where}) was not looked at: {problem}"
                )
    return paths, notes


def docker_root(conf: str | None = None, *, owner: int = 0) -> tuple[str, str]:
    """(Docker's data root, why its settings file was left out or "").

    ``data-root`` of ``daemon.json`` when that is a regular file of *owner* (root) and a
    small JSON object; else the default. A link (config management keeps the file
    elsewhere) is followed only when it is *owner*'s and nobody but root could have put
    it, or a directory on the way to what it names, there (``_through_links``, as for
    the data root). A file that is anything else is not followed, waited on or
    believed: the default is used and the reason comes back.
    """
    conf = conf or DOCKER_CONF

    def odd(why: str) -> tuple[str, str]:
        return DOCKER_ROOT, f"{conf} was not used ({why}); {DOCKER_ROOT} was assumed"

    target, why = _through_links(conf, owner)
    if why:
        return odd(why)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except FileNotFoundError:
        return DOCKER_ROOT, ""
    except OSError as exc:
        return odd(f"it cannot be read: {exc.strerror}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return odd("it is not a regular file")
        if st.st_uid != owner:
            return odd("it does not belong to root")
        data = os.read(fd, _CONF_CAP + 1)  # a short read only makes it "not JSON"
    except OSError as exc:
        return odd(f"it cannot be read: {exc.strerror}")
    finally:
        os.close(fd)
    if len(data) > _CONF_CAP:
        return odd(f"it is over {_CONF_CAP} bytes")
    try:
        conf_data = json.loads(data)
    except ValueError:  # not JSON, or not UTF-8
        return odd("it is not JSON")
    if not isinstance(conf_data, dict):
        return odd("it is not a JSON object")
    root = conf_data.get("data-root")
    if root is None:
        return DOCKER_ROOT, ""
    if not isinstance(root, str) or not root.startswith("/") or ".." in root.split("/"):
        return odd("its data-root is not a plain absolute path")
    return os.path.normpath(root), ""


def _through_links(path: str, owner: int) -> tuple[str, str]:
    """(what *path* names once its links are followed, why it was not followed or "").

    Each link on the way must be *owner*'s and sit in a directory reached through
    root's directories only, and so must the file at the end: then nobody but root
    chose where the name leads. A path that is no link comes back as it is.
    """
    here = path
    for hop in range(41):
        try:
            st = os.lstat(here)
        except OSError:
            return here, ""  # not there, or not readable: the open says which
        if not stat.S_ISLNK(st.st_mode):
            problem = iso.chain_problem(os.path.dirname(here)) if hop else None
            return here, f"it is a link to {here}: {problem}" if problem else ""
        if st.st_uid != owner:
            return "", "it is a link that does not belong to root"
        folder = os.path.dirname(here)
        problem = iso.chain_problem(folder)
        if problem is not None:
            return "", f"it is a link, and {problem}"
        # From the real directory: only root can change where that leads.
        base, target = os.path.realpath(folder), os.readlink(here)
        if ".." not in target.split("/"):
            here = os.path.normpath(os.path.join(base, target))
            continue
        # `..` after a name that is a link is the parent of where that link leads,
        # which the string does not say. The directory part is walked as the kernel
        # does, and only through root's directories (``chain_problem`` does both).
        name = os.path.basename(target)
        if name in ("", ".", ".."):
            return "", "it is a link to a directory"
        up = os.path.dirname(os.path.join(base, target))
        problem = iso.chain_problem(up)
        if problem is not None:
            return "", f"it is a link through `..`, and {problem}"
        here = os.path.join(os.path.realpath(up), name)
    return "", "it goes through too many links"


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
    name = tailscale.dns_name(ctx) or socket.gethostname()
    return name if _HOST.fullmatch(name) else "<this-host>"


def _mode(
    ctx: Ctx, name: str, asked: Containers | None, stored: ManagedUser | None, present: bool
) -> tuple[Containers, str]:
    """(the containers mode of this run, where it comes from).

    Only a typed ``--containers root-daemon`` gives Docker to an account that does not
    have it. A flag left out keeps what the account has: the mode stored with it, and
    for an account from before the mode was stored (or one being taken over) whether
    it is in the docker group now.
    """
    if asked is not None:
        return asked, "--containers"
    if stored is not None and stored.containers is not None:
        return stored.containers, "stored with the account"
    if stored is None and not present:
        return "root-daemon", "the default for a new account"
    if present and "docker" in um.groups_of(ctx, name):
        return "root-daemon", "the account is already in the docker group"
    return "none", "the account is not in the docker group"


def _account(
    ctx: Ctx, user: ManagedUser, *, docker_ok: bool, root: Path, widen: bool, join: bool
) -> tuple[Step, set[str]]:
    """Create or converge the account; (its row, its groups). Raises when it could not.
    Without *widen* its sudo rights are only narrowed (``reconcile.apply_user``).
    Without *join* it is not added to the docker group (``_joins_docker``)."""
    name = user.name
    prune_stale_sudoers(ctx)  # before this account can be given a recycled uid
    # What the account loses (sudo, the admin groups, the docker group) it loses in
    # apply_user, before anything runs as it; apply_user says what it really removed,
    # and on every run what sudo rights the account has from elsewhere.
    refused: list[bs.HostInstallRefused] = []

    def install_profile(c: Ctx, u: ManagedUser) -> None:
        # The last thing apply_user does: the account is there and applied by now.
        try:
            bootstrap(c, u, root=root)
        except bs.HostInstallRefused as exc:
            refused.append(exc)

    if not apply_one(
        ctx, user, bootstrap=install_profile,
        drop_groups=("docker",) if user.containers == "none" else (), check_sudo=True,
        widen=widen,
    ):
        raise AccountsError(f"{name} could not be created or updated (the error is above)")
    groups = um.groups_of(ctx, name)
    if not user.enabled:
        return Step(
            "account", "needed", f"{name} is disabled and stays disabled",
            f"sudo devboost accounts enable {name}",
        ), groups
    step = Step("account", "ready", name)
    if refused:
        # Refused before it was tried, to leave what is installed alone: the owner's
        # call, not a change of this run's that did not take (``Step.failed``).
        no = refused[0]
        log.warn(f"runner: {log.printable(str(no), one_line=True)}")
        wanted = ", ".join(no.packages)
        # Only these: the other modules' host steps ran, and may have installed theirs.
        step = Step(
            "account", "needed",
            f"{name} exists, with its caps and rights, but its profile was not installed: "
            f"installing {wanted} {no.reason}, so {wanted} "
            f"{'was' if len(no.packages) == 1 else 'were'} not installed. "
            "Install it yourself, then run this command again",
            no.fix,
        )
    if join and "docker" not in groups:
        # The account is there, applied and bootstrapped whatever happens here.
        if not docker_ok:
            log.warn(
                f"runner: {name} was not added to the docker group: Docker is not ready "
                "on this machine (see below). Run this command again once it is; no "
                "flag is needed, the mode is stored with the account."
            )
            step = replace(
                step,
                detail=f"{step.detail}; not in the docker group yet: Docker is not ready. "
                "Run this command again once it is (no flag needed)",
            )
        elif ctx.ex.run(["getent", "group", "docker"]).code == 2:  # getent(1): key not found
            # A Docker installed as a snap creates no docker group. Not made here: who
            # may reach an existing Docker's socket is its owner's decision.
            step = replace(
                step,
                detail=f"{step.detail}; this machine has no docker group (a Docker "
                f"installed as a snap creates none), so {name} cannot use Docker: only "
                "root can reach its socket. Giving a group that access is your decision; "
                "this command does not create the group",
            )
        else:
            added = ctx.ex.run(["usermod", "-aG", "docker", name], sudo=True)
            if added.ok:
                groups.add("docker")
            else:
                why = added.stderr.strip().splitlines()[-1:] or [f"exit {added.code}"]
                step = replace(
                    step, failed=True,
                    detail=f"{step.detail}; adding it to the docker group failed "
                    f"({why[0]}). Run this command again",
                )
    if user.containers == "root-daemon" and "docker" in groups:
        log.warn(
            f"runner: {name} is in the docker group. That is root on this machine in practice."
        )
    return step, groups


def _restage(ctx: Ctx, root: Path) -> None:
    """Become this same command from the root-owned copy of the binary, when this
    process is the frozen binary from somewhere else (an admin's ~/.local/bin).

    Every step after this then runs from a file only root can replace: the git key step
    and the account's bootstrap start a child that becomes the account, and refuse to
    from anything else. The same staging call as the bootstrap's own hand-over
    (``bootstrap._hand_to_root``); the copy then replaces this process (``execve``), so
    it is the same pid on the same terminal: a signal, Ctrl-C included, reaches the
    process doing the work, and its exit status is the command's. It starts in
    ``SAFE_CWD`` (where ``provision`` put this process) with the environment of a
    system-scoped command, which keeps this
    run's ``DEVBOOST_*`` settings and sudo's ``SUDO_UID``; *root* is absolute and is
    passed on when it is not the default.
    """
    if getattr(sys, "_MEIPASS", None) is None or iso.runs_staged():
        return
    if os.environ.get(STAGED_VAR):  # the copy was started and is not the staged one
        log.error(
            f"runner: the copy of devboost in {iso.STAGE_DIR} did not start as that "
            "copy. Stopped, so that it is not started again."
        )
        raise typer.Exit(1)
    try:
        staged = str(iso.stage_binary(RootExecutor(ctx.ex)))
    except AccountsError as exc:
        log.error(f"runner: {log.printable(str(exc), one_line=True)}. Nothing was changed.")
        raise typer.Exit(1) from None
    argv = [staged, *sys.argv[1:]]
    if root != settings.root:
        argv += ["--root", str(root)]  # the last one given is the one read
    env = {**_system_env(None), STAGED_VAR: "1"}
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execve(staged, argv, env)  # in SAFE_CWD: ``provision`` went there first
    except OSError as exc:
        log.error(
            f"runner: could not start {staged} ({exc.strerror}). Only that copy was "
            "written; nothing else was changed."
        )
        raise typer.Exit(1) from None


def _print_recipe(user: ManagedUser, mode_from: str, order: list[str]) -> None:
    sudo = "" if user.privilege == "none" else "  (sudo: a runner account does not need it)"
    docker = (
        "; the docker group: root on this machine in practice"
        if user.containers == "root-daemon" else ""
    )
    lines = [
        "runner account (dry run: nothing is saved or changed)",
        f"  name: {user.name}",
        f"  ram: {user.ram or 'no cap'}",
        f"  cpu: {user.cpu or 'no cap'}",
        f"  tasks: {user.tasks or 'no cap'}",
        f"  disk: {user.disk or 'no quota'}",
        f"  privilege: {user.privilege}{sudo}",
        f"  containers: {user.containers} ({mode_from}{docker})",
        f"  ssh keys: {len(user.ssh_authorized_keys)}",
        f"  enabled: {'yes' if user.enabled else 'no'}",
        f"profile {PROFILE}, installed as {user.name}, in this order:",
        *(f"  {module}" for module in order),
    ]
    typer.echo("\n".join(lines))


_ENDS = reconcile.ENDS
_JOINS = "joins the docker group once Docker is ready"


def _joins_docker(
    user: ManagedUser, held: Collection[str], *, present: bool, typed: bool
) -> bool:
    """Does this run add *user* to the docker group (once Docker is ready)?

    A new account with the mode ``root-daemon`` does, and so does a typed
    ``--containers root-daemon``. A run without the flag only finishes an add that was
    never done (Docker was not ready then): once the account has been in the group
    (``docker_group_added``), out of it means its owner took it out, and it stays out.
    """
    if user.containers != "root-daemon" or "docker" in held:
        return False
    return not present or typed or not user.docker_group_added


def _would_change(
    stored: ManagedUser | None,
    user: ManagedUser,
    held: Collection[str],
    *,
    pending: bool,
    dropin: str | None,
    uid: int,
    admin: str,
    widen: bool,
    looked: bool,
    join: bool = False,
    reopen: str = "",
) -> tuple[list[str], list[str]]:
    """(what applying *user* changes for an account that exists, besides its caps;
    what it leaves narrower than stored, or could not read).

    The key list from the stored row (root never reads the account's own file); the
    sudo rules and the groups from the machine, as ``apply_user`` decides them: *held*
    are the account's groups now, *dropin* the text of its sudoers drop-in (None when
    it was not read), *uid* its uid, *join* whether the run adds it to the docker
    group, *reopen* what opening the lock of a disable is said to do
    (``reconcile.reopen_line``), empty when there is none. Every right the apply
    takes away is said with what that ends.
    Without *looked* (`--no-apply`: the machine is not read, and nothing is applied)
    only what the saved row changes is said: the key list and the sudo commands.
    Reads nothing: one answer for the dry run's row and for the lines a real run
    prints before it applies.
    """
    out: list[str] = []
    new = user.ssh_authorized_keys
    if not user.enabled:
        pass  # nothing runs as a disabled account: its keys are not written
    elif stored is None:
        # A take-over: what the account's own file holds is not read, and is replaced.
        out.append(
            f"ssh keys: its authorized_keys is replaced ({len(new)} "
            f"key{'' if len(new) == 1 else 's'})"
        )
    elif stored.ssh_authorized_keys != new:
        old = stored.ssh_authorized_keys
        out.append(f"ssh keys: the list is replaced ({len(old)} -> {len(new)})")
    if not looked:
        if stored is not None and stored.sudo_commands != user.sudo_commands:
            old, cmds = stored.sudo_commands, user.sudo_commands
            out.append(f"sudo commands {', '.join(old) or 'none'} -> {', '.join(cmds) or 'none'}")
        return out, []
    rights, notes = reconcile.rights_preview(
        user, held, dropin, uid=uid, admin=admin, widen=widen
    )
    out += rights
    if user.containers == "none" and "docker" in held:
        out.append(f"leaves the docker group; {_ENDS}")
    if join:
        out.append(_JOINS)
    elif user.containers == "root-daemon" and "docker" not in held:
        notes.append(
            "containers root-daemon is stored for it and it has been in the docker "
            "group, but it is not in it now: left out (pass --containers root-daemon "
            "to put it back)"
        )
    if pending:
        out.append(f"an earlier run could not end its processes; {_ENDS}")
    elif reopen and user.enabled:
        # `accounts disable`, then the row enabled by hand: that lock is dev-boost's.
        out.append(reopen)
    return out, notes


def _account_preview(
    user: ManagedUser, *, stored: ManagedUser | None, present: bool, changed: list[str],
    notes: list[str], join: bool,
) -> Step:
    """The account row of a dry run: what a real run would create or change. *notes*
    are what it would leave as it is and says so. *join*: a new account is added to
    the docker group (for one that exists it is in *changed*)."""
    name = user.name
    also = "".join(f"; {note}" for note in notes)
    if not user.enabled:
        # Still tightened by the apply (``reconcile.apply_user``): what it loses is said.
        loses = f"; {', '.join(changed)}" if changed else ""
        return Step(
            "account", "needed", f"{name} is disabled and stays disabled{loses}{also}",
            f"sudo devboost accounts enable {name}",
        )
    if not present:
        joins = "; would join the docker group once Docker is ready" if join else ""
        return Step("account", "would-install", f"create {name}{joins}")
    if stored is None:
        loses = f": {', '.join(changed)}" if changed else ""
        return Step(
            "account", "would-install", f"take over the existing account {name}{loses}{also}"
        )
    if changed:
        return Step("account", "would-install", f"change {name}: {', '.join(changed)}{also}")
    if notes == ["sudo rules could not be read without root"]:
        return Step("account", "ready", f"{name}{also}")  # not "nothing to change"
    return Step("account", "ready", f"{name}, nothing to change{also}")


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
    not given": a new account gets the default, an account that is already managed
    keeps what it has. Its caps are never raised and its rights never widened by a flag
    that was left out: an account that exists gets a sudo right it does not have on
    the machine only from a typed ``--privilege`` or ``--sudo-cmd``, whatever its
    stored row says."""
    # 1) the values, before any system call.
    asked_tier, asked_mode = _check_values(
        name=name, ram=ram, cpu=cpu, disk=disk, tasks=tasks, ssh_keys=ssh_keys,
        containers=containers, privilege=privilege, sudo_commands=sudo_commands,
    )
    applying = apply and not dry_run
    if applying and os.geteuid() != 0:
        # Said before anything is read or saved: the machine-level steps, the account,
        # its caps and its sudo rights are root's to set, and its profile is installed
        # by a process that drops from root to the account.
        _refuse("runner: run it as root (`sudo devboost runner`)")
    if not root.is_absolute():
        # Made absolute once, for every path below: what root starts begins in
        # SAFE_CWD, never in the caller's directory. Only a relative --root asks where
        # that is; a directory that is gone does not matter to an absolute one.
        try:
            root = Path(os.path.normpath(Path.cwd() / root))
        except OSError:
            _refuse(
                "runner: --root is a relative path and the directory this was started "
                "in cannot be read. Pass an absolute --root. Nothing was changed."
            )
    if applying:
        # Before anything is read: this process, the copy it may hand over to and
        # every command either starts stand in a directory only root can write, never
        # in the caller's (which may be an account's home, or gone).
        os.chdir(SAFE_CWD)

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
    # A flag that was not given keeps the stored tier: falling back to "none" would
    # narrow it, but applying that ends the account's sessions and jobs.
    tier: Privilege = asked_tier or (stored.privilege if stored is not None else "none")
    if sudo_commands and tier != "allowlist":
        _refuse(_SUDO_CMD_ONLY)
    # Commands stored under another tier are not this allowlist's: never reused.
    kept_commands = (
        stored.sudo_commands if stored is not None and stored.privilege == "allowlist" else ()
    )
    if tier == "allowlist" and not (sudo_commands or kept_commands):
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

    # 3) the recipe: all of it before the first write (the root-owned copy included), so
    # a lookup that refuses refuses with nothing changed.
    try:
        mode, mode_from = _mode(ctx, name, asked_mode, stored, present)
        # Reads, and only for a run that shows or applies what the account loses: its
        # groups, and its sudoers drop-in as the apply reads it. Without root that
        # file is not asked for (sudo would prompt for a password in a dry run).
        looked = present and (dry_run or apply)
        as_root = (dry_run or apply) and os.geteuid() == 0
        held = um.groups_of(ctx, name) if looked else set()
        # The drop-ins the real run removes before the apply (``_account``): one that
        # names a uid its account no longer has. This account's is gone by the apply.
        stale = um.stale_sudoers(ctx) if as_root else []
        dropin, uid = None, 0
        if looked and as_root:
            uid = um.uid_of(ctx, name)
            dropin = "" if name in stale else um.read_sudoers(ctx, name)
        admin = um.admin_group(ctx) if looked and tier in ("full", "nopasswd") else ""
        # The lock of a disable that this run opens, and what the record of it keeps. A
        # row that stays disabled keeps its record, and nothing of it is opened.
        reopen = ""
        enabled = stored is None or stored.enabled
        if looked and enabled and reconcile.disabled_note(name).exists():
            reopen = reconcile.reopen_line(ctx, name, read=as_root)
    except AccountsError as exc:
        log.error(f"runner: {log.printable(str(exc), one_line=True)}. Nothing was changed.")
        raise typer.Exit(1) from None
    changed: list[str] = []
    if stored is None:
        default_ram, default_cpu = default_caps(*machine_size())
        user = runner_user(
            # The admin's own keys are looked for here only: when the account is made.
            name=name, ssh_keys=ssh_keys or _own_keys(users.names()),
            ram=ram or default_ram, cpu=cpu or default_cpu, disk=disk or None,
            tasks=tasks or DEFAULT_TASKS, privilege=tier, sudo_commands=sudo_commands,
            containers=mode,
        )
    else:
        # The stored row with only what was typed changed: caps the owner lowered with
        # `accounts edit` are never raised back to the defaults, a key list the owner
        # emptied (Tailscale SSH only) stays empty, and its shell, lock and linger
        # settings are the owner's.
        user = replace(
            stored,
            ssh_authorized_keys=ssh_keys or stored.ssh_authorized_keys,
            ram=ram or stored.ram, cpu=cpu or stored.cpu, disk=disk or stored.disk,
            tasks=tasks or stored.tasks, privilege=tier,
            sudo_commands=(sudo_commands or kept_commands) if tier == "allowlist" else (),
            containers=mode,
            # In the group now, or put in it since this mode was stored.
            docker_group_added=mode == "root-daemon" and (
                "docker" in held
                or (stored.containers == "root-daemon" and stored.docker_group_added)
            ),
        )
        changed = [
            f"{field} {getattr(stored, field) or 'none'} -> {getattr(user, field) or 'none'}"
            for field in ("ram", "cpu", "tasks", "disk", "privilege")
            if getattr(stored, field) != getattr(user, field)
        ]
        if stored.containers not in (None, mode):
            changed.append(f"containers {stored.containers} -> {mode}")
    # Everything a real run would change or take away, known before the first write:
    # the dry run's account row, and the line a real run prints before it applies.
    # Only a sudo flag that was typed gives an account that exists what it does not
    # have. Without one its rights are only narrowed: a group or a rule its owner took
    # away by hand is not put back because the stored row still names it.
    widen = not present or asked_tier is not None or bool(sudo_commands)
    # The same rule for the docker group: only the typed flag puts back what its owner
    # took away; a run without it finishes an add that was never done.
    join = _joins_docker(user, held, present=present, typed=asked_mode == "root-daemon")
    notes: list[str] = []
    if name in stale:
        changed.append("its sudoers file is removed: the uid in it is no longer its own")
    if present:
        more, notes = _would_change(
            stored, user, held, pending=reconcile.kill_marker(name).exists(),
            dropin=dropin, uid=uid, admin=admin, widen=widen, looked=looked,
            join=join and looked, reopen=reopen,
        )
        changed += more
    if applying:
        # From here every package install, by this process and by the ones it starts
        # (the staged copy, the account's bootstrap), restarts no running service, and
        # no temporary file of root's goes to a directory the caller chose (`sudo -E`)
        # unless that directory is root's alone (the way out of a noexec /tmp).
        os.environ[pkg.KEEP_SERVICES_VAR] = "1"
        drop_unsafe_temp_env()
        tempfile.tempdir = None  # asked again, from the environment as it is now
        _restage(ctx, root)

    if changed:  # a disabled account's too: the apply still takes its rights away
        say = log.warn if any(_ENDS in what for what in changed) else log.info
        say(f"runner: {name} changes: {', '.join(changed)}")
    for note in notes:
        log.warn(f"runner: {name}: {note}")
    for other in stale:
        if other != name:
            log.warn(
                f"runner: the sudoers file of {other} is removed: the uid in it is no "
                f"longer {other}'s"
            )
    if adopting:
        log.warn(
            f"runner: taking over {name}: its sudo and docker rights will be set to "
            f"privilege {user.privilege}, containers {mode} ({mode_from})"
        )
    report = _Report()
    with_docker = mode == "root-daemon"

    def docker_step() -> Step:
        if not with_docker:
            why = "--containers none" if asked_mode else f"containers none: {mode_from}"
            return report.add(Step("docker", "skipped", why))
        return report.run("docker", lambda: docker.ensure(ctx))

    groups: set[str] = set()

    def trusted() -> Step:
        problem = nix.trusted_problem(ctx, name, groups)
        if problem:
            return Step("nix-trusted", "needed", problem)
        return Step("nix-trusted", "ready", f"{name} is not a Nix trusted user")

    if dry_run:
        # The recipe, then what each step finds: its own dry run. All eight rows.
        _print_recipe(user, mode_from, module_order())
        report.run("nix", lambda: nix.ensure(ctx))
        docker_step()
        report.run(
            "io-scheduler", lambda: _scheduler(ctx, user, home=True, docker=with_docker)
        )

        groups = set(held)

        def preview() -> Step:
            return _account_preview(
                user, stored=stored, present=present, changed=changed, notes=notes,
                join=join,
            )

        report.run("account", preview)
        report.run("git-key", lambda: gitkey.ensure(ctx, name)[0])
        report.run("nix-trusted", trusted)  # it only reads; by name before the account is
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
        again = ""
        if present and user.privilege != "none" and widen:
            # The row alone gives an account that exists no sudo right it lacks.
            again = (
                f" {name} exists already: type the sudo flags again on that run "
                "(--privilege, --sudo-cmd), or the sudo rights it does not have now "
                "are not given."
            )
        log.info(
            f"runner: {name} saved, nothing applied or installed. Run devboost runner "
            f"again without --no-apply to set the machine up.{again}"
        )
        return

    # 4) what the machine needs first, then the account, then what needs the account.
    # Tailscale is last: its sign-in can wait for the owner.
    log.info(f"runner: {name} containers: {mode} ({mode_from})")
    report.run("nix", lambda: nix.ensure(ctx))
    docker_step()
    users[name] = user
    reconcile.save(ctx, users)
    if user.privilege != "none":
        log.warn(f"runner: {name} has sudo ({user.privilege}). A runner account does not need it.")
    made = False  # the account is there and applied, enabled or not

    def account() -> Step:
        nonlocal groups, made
        step, groups = _account(
            ctx, user, root=root, docker_ok=with_docker and report.ok("docker"),
            widen=widen, join=join,
        )
        made = True
        if with_docker and "docker" in groups and not user.docker_group_added:
            # Written down once it is done: out of the group later is its owner's doing.
            users[name] = replace(user, docker_group_added=True)
            reconcile.save(ctx, users)
        return step

    report.run("account", account)
    usable = report.ok("account")  # with its profile: a runner
    enabled = made and user.enabled  # there to be given a key, whatever its profile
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

    if enabled:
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
