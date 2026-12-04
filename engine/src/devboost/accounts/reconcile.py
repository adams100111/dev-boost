"""Converge one managed user to its declared state, idempotently."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from devboost.accounts.config import AccountsError, ManagedUser, dump_users_toml, users_path
from devboost.core import log
from devboost.exec.primitives import usermgmt as um
from devboost.model import Ctx

Bootstrap = Callable[[Ctx, ManagedUser], None]


def home_of(user: ManagedUser) -> str:
    return f"/home/{user.name}"


def _sudo_commands(content: str | None) -> set[str]:
    """The commands one drop-in line grants (``sudoers_content``'s own format)."""
    if not content or "NOPASSWD:" not in content:
        return set()
    return {c.strip() for c in content.split("NOPASSWD:", 1)[1].split(",") if c.strip()}


def _apply_privilege(ctx: Ctx, user: ManagedUser, uid: int) -> list[str]:
    """Set the account's sudo tier; return the rights it had and lost (for the caller
    to act on: they are still held by whatever the account is running)."""
    lost: list[str] = []
    if user.privilege in ("full", "nopasswd"):
        um.add_admin_group(ctx, user.name)
    else:
        lost += [f"the {group} group" for group in um.remove_admin_group(ctx, user.name)]
    content = um.sudoers_content(f"#{uid}", user.privilege, user.sudo_commands)
    had, has = _sudo_commands(um.read_sudoers(ctx, user.name)), _sudo_commands(content)
    if content is None:
        um.remove_sudoers(ctx, user.name)
    else:
        um.write_sudoers(ctx, user.name, content)
    if "ALL" not in has and had - has:
        lost.append("sudo without a password for " + ", ".join(sorted(had - has)))
    return lost


def report_other_sudo(ctx: Ctx, user: ManagedUser) -> None:
    """Warn about sudo rights *user* has that dev-boost did not give it.

    Asked of sudo itself, by root, after dev-boost's own file and the admin groups are
    gone: whatever is still listed comes from another sudoers entry, which dev-boost
    neither wrote nor removes. An answer that cannot be read is said to be unread.
    """
    rights = um.sudo_rights(ctx, user.name)
    if rights is None:
        log.warn(
            f"{user.name}: could not check what sudo rights it still has — run "
            f"`sudo -l -U {user.name}` and remove any rule you did not mean to keep"
        )
    elif rights:
        shown = log.printable("; ".join(rights), limit=600, one_line=True)
        log.warn(
            f"{user.name}: still has sudo rights that dev-boost did not give it and does "
            f"not remove ({shown}) — they come from another entry in /etc/sudoers or "
            "/etc/sudoers.d"
        )


def kill_marker(name: str) -> Path:
    """The file that says *name*'s processes still have to be ended.

    It sits next to users.toml, in the registry's root-owned directory: a managed
    account cannot make or remove it. It is not a field of the user's row, because
    `runner`, `brain` and `accounts edit` build the row again from their flags.
    """
    return users_path().parent / f"kill-pending-{name}"


def _tighten(
    ctx: Ctx, user: ManagedUser, uid: int, drop_groups: tuple[str, ...], check_sudo: bool
) -> list[str]:
    """Take from an account that exists what it must not have; return what it lost.

    The sudo tier and the groups. When the account should have no sudo, and either
    something was removed or the caller asks (*check_sudo*), sudo itself is asked what
    the account may still run, before anything that can fail.
    """
    lost = _apply_privilege(ctx, user, uid)
    lost += [f"the {group} group" for group in um.remove_from_groups(ctx, user.name, drop_groups)]
    if user.privilege == "none" and (lost or check_sudo):
        report_other_sudo(ctx, user)
    return lost


def _root(ctx: Ctx, *argv: str) -> None:
    res = ctx.ex.run(list(argv), sudo=True)
    if not res.ok:
        raise AccountsError(f"{' '.join(argv)} failed (exit {res.code})")


def _kill(ctx: Ctx, user: ManagedUser, uid: int) -> None:
    """End what the account runs; the caller has locked it.

    The marker is written before the kill and removed only after its proof, so a kill
    that does not finish (or a run that is interrupted) is tried again by the next
    apply or enable, whatever that one removes.
    """
    marker = str(kill_marker(user.name))
    _root(ctx, "touch", marker)
    try:
        um.end_processes(ctx, user.name, uid)
    except AccountsError as exc:
        raise AccountsError(
            f"{exc}. {user.name} stays locked and without the rights that were removed; "
            "the next `devboost accounts apply` (or re-run) tries again"
        ) from exc
    _root(ctx, "rm", "-f", marker)


def _end_processes(ctx: Ctx, user: ManagedUser, uid: int, lost: list[str]) -> None:
    """End what an enabled account runs, with the account already locked and capped.

    A group or a sudo rule that is removed stays in every process the account already
    runs (credentials are read when a process starts). The account is unlocked only
    after a clean kill (``_kill``).
    """
    _kill(ctx, user, uid)
    um.unlock(ctx, user.name)
    why = f"lost {', '.join(lost)}" if lost else "an earlier run could not end its processes"
    log.warn(
        f"{user.name}: {why}; its sessions and processes were ended, because a running "
        "process keeps the rights it started with"
    )


def apply_user(
    ctx: Ctx,
    user: ManagedUser,
    *,
    bootstrap: Bootstrap | None = None,
    drop_groups: tuple[str, ...] = (),
    check_sudo: bool = False,
) -> None:
    """Converge *user*. Root's part first, then what runs as the account.

    The account may be hostile and owns its home: it can make any command that runs as
    it fail or hang. So everything root enforces on it (lock, privilege, caps, quota,
    linger) is applied before the first such command, and a re-apply can always tighten
    the account. The key write raises ``AccountsError`` when the account blocks it.

    When a right was removed, or an earlier kill is still pending (``kill_marker``),
    the account's processes are ended. Before that kill the account is locked, without
    the rights and capped, so a kill that fails leaves it that way (``_end_processes``).

    *drop_groups* are groups the account must not be in (a runner without container
    access: ``docker``). A disabled account is tightened the same way, then locked.
    *check_sudo* has the account's remaining sudo rights checked and reported even when
    nothing was removed (a create, an adoption, every `runner` run).
    """
    if not user.enabled:
        if um.exists(ctx, user.name):
            uid = um.uid_of(ctx, user.name)
            _tighten(ctx, user, uid, drop_groups, check_sudo)
            um.set_slice(ctx, uid, ram=user.ram, cpu=user.cpu, tasks=user.tasks)
        disable_user(ctx, user)
        return
    home = home_of(user)
    shell = "/usr/sbin/nologin" if user.lock_shell else user.shell
    if user.disk is not None and um.fstype_of(ctx, "/home") == "btrfs":
        um.ensure_subvolume(ctx, home)
        um.ensure_user(ctx, user.name, shell=shell, home=home)
    else:
        um.ensure_user(ctx, user.name, shell=shell)
    uid = um.uid_of(ctx, user.name)
    lost = _tighten(ctx, user, uid, drop_groups, check_sudo)
    kill = bool(lost) or kill_marker(user.name).exists()
    if kill:
        um.lock(ctx, user.name)
    um.set_slice(ctx, uid, ram=user.ram, cpu=user.cpu, tasks=user.tasks)
    if kill:
        _end_processes(ctx, user, uid, lost)
    if user.disk is not None:
        status = um.set_quota(ctx, user.name, home, user.disk)
        (log.ok if status == "enforced" else log.warn)(f"{user.name}: disk quota {status}")
    (um.enable_linger if user.linger else um.disable_linger)(ctx, user.name)
    # Root's part is done. From here on commands run as the account.
    um.set_authorized_keys(ctx, user.name, user.ssh_authorized_keys)
    if bootstrap is not None and user.bootstrap_profiles:
        bootstrap(ctx, user)


def disable_user(ctx: Ctx, user: ManagedUser) -> None:
    """Lock the account and leave none of its processes running.

    Locked first, so nothing new can log in while the rest is ended. Linger is turned
    off: a lingering user's manager is started again at boot, with the account's own
    units. ``enable`` re-applies the account, which turns linger back on.
    """
    if not um.exists(ctx, user.name):
        return
    uid = um.uid_of(ctx, user.name)
    um.lock(ctx, user.name)
    um.disable_linger(ctx, user.name)
    _kill(ctx, user, uid)


def enable_user(ctx: Ctx, user: ManagedUser) -> None:
    """Unlock and re-apply. With a kill still pending (a disable or an apply whose kill
    did not finish) the account stays locked until ``apply_user`` has ended its
    processes; it is unlocked there, after the proof."""
    if not kill_marker(user.name).exists():
        um.unlock(ctx, user.name)
    apply_user(ctx, user)


def delete_user(ctx: Ctx, user: ManagedUser, *, purge: bool = False) -> None:
    """Remove the account. Any failure raises with the account locked, capped and
    without sudo, and the caller keeps it in the registry.

    What gives the account rights goes first (the sudoers drop-in, the admin groups):
    a delete that stops half-way must never leave it with more than it had. What holds
    it down (the caps, the quota) goes last, only once ``userdel`` has succeeded and the
    account is really gone, so a surviving process is never left uncapped.
    """
    um.remove_sudoers(ctx, user.name)
    if not um.exists(ctx, user.name):
        return
    uid = um.uid_of(ctx, user.name)
    um.lock(ctx, user.name)
    um.remove_admin_group(ctx, user.name)
    um.disable_linger(ctx, user.name)
    um.end_processes(ctx, user.name, uid)
    um.delete(ctx, user.name)
    _root(ctx, "rm", "-f", str(kill_marker(user.name)))
    um.clear_slice(ctx, uid)
    if user.disk is not None:
        # By uid: the name is gone, and the uid may be handed to the next account.
        um.clear_quota(ctx, str(uid), home_of(user))
    if purge:
        ctx.ex.run(["find", "/", "-xdev", "-uid", str(uid), "-delete"], sudo=True)


def save(ctx: Ctx, users: Mapping[str, ManagedUser]) -> None:
    path = users_path()
    ctx.ex.run(["install", "-d", "-m", "755", str(path.parent)], sudo=True)
    ctx.ex.run(["tee", str(path)], sudo=True, stdin=dump_users_toml(users))
