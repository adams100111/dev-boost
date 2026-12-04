"""Converge one managed user to its declared state, idempotently."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from devboost.accounts.config import ManagedUser, dump_users_toml, users_path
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


def _take_away(
    ctx: Ctx, user: ManagedUser, uid: int, drop_groups: tuple[str, ...], adopted: bool = False
) -> None:
    """Root's tightening of an account that exists, and its consequence.

    A group or a sudo rule that is removed stays in every process the account already
    runs (credentials are read when a process starts). So when anything was really
    removed, the account's sessions and processes are ended, before anything runs as
    the account, and the output says which rights and why.
    """
    lost = _apply_privilege(ctx, user, uid)
    lost += [f"the {group} group" for group in um.remove_from_groups(ctx, user.name, drop_groups)]
    if lost:
        um.end_processes(ctx, user.name, uid)
        log.warn(
            f"{user.name}: lost {', '.join(lost)}; its sessions and processes were ended, "
            "because a running process keeps the rights it started with"
        )
    if user.privilege == "none" and (lost or adopted):
        report_other_sudo(ctx, user)


def apply_user(
    ctx: Ctx,
    user: ManagedUser,
    *,
    bootstrap: Bootstrap | None = None,
    drop_groups: tuple[str, ...] = (),
    adopted: bool = False,
) -> None:
    """Converge *user*. Root's part first, then what runs as the account.

    The account may be hostile and owns its home: it can make any command that runs as
    it fail or hang. So everything root enforces on it (lock, privilege, caps, quota,
    linger) is applied before the first such command, and a re-apply can always tighten
    the account. The key write raises ``AccountsError`` when the account blocks it.

    *drop_groups* are groups the account must not be in (a runner without container
    access: ``docker``). A disabled account is tightened the same way, then locked.
    *adopted* says the account existed before dev-boost managed it: its remaining sudo
    rights are then checked and reported even when nothing was removed.
    """
    if not user.enabled:
        if um.exists(ctx, user.name):
            _take_away(ctx, user, um.uid_of(ctx, user.name), drop_groups, adopted)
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
    _take_away(ctx, user, uid, drop_groups, adopted)
    um.set_slice(ctx, uid, ram=user.ram, cpu=user.cpu, tasks=user.tasks)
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
    um.end_processes(ctx, user.name, uid)


def enable_user(ctx: Ctx, user: ManagedUser) -> None:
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
