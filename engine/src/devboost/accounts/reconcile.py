"""Converge one managed user to its declared state, idempotently."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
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


#: Said with every change that makes root lock the account and end what it runs: a
#: right that is removed stays in every process the account already runs.
ENDS = "this ends its sessions and jobs"


@dataclass(frozen=True)
class DropinChange:
    """What one apply does to the account's sudoers drop-in.

    ``grant`` is what the drop-in grants afterwards: the commands (``("ALL",)`` for
    every command), ``()`` for no drop-in, None when the file is left exactly as it is.
    ``gone`` and ``gained`` are the commands the account loses and gets; ``withheld``
    the ones stored for it that the machine does not have and this apply does not put
    back.
    """

    grant: tuple[str, ...] | None
    gone: tuple[str, ...]
    gained: tuple[str, ...]
    withheld: tuple[str, ...]


def dropin_change(user: ManagedUser, dropin: str, *, widen: bool) -> DropinChange:
    """The change from *dropin* (the text on disk, empty for none) to *user*'s tier.

    With *widen* the stored tier is written, whatever is there. Without it the account
    never gets more than the drop-in on disk grants: a command that is stored but not
    there is left out, and a file that grants less than a stored ``nopasswd`` stays as
    it is. So does a file with no command in dev-boost's own format (its owner wrote
    something else there) under a tier that has a drop-in: what it grants is not known
    to be more. What is written is always built from the stored commands, never from
    the text on disk. One function for the apply and for what is announced before it.
    """
    wanted = {"nopasswd": ("ALL",), "allowlist": user.sudo_commands}.get(user.privilege, ())
    had = _sudo_commands(dropin)
    grant: tuple[str, ...] | None = wanted
    if not widen and "ALL" not in had:
        if "ALL" in wanted or (wanted and not had):
            grant = None if dropin.strip() else ()  # as it is; one that is gone stays gone
        else:
            grant = tuple(c for c in wanted if c in had)
    after = had if grant is None else set(grant)
    return DropinChange(
        grant=grant,
        gone=() if "ALL" in after else tuple(sorted(had - after)),
        gained=() if "ALL" in had else tuple(sorted(after - had)),
        withheld=tuple(c for c in wanted if c not in after and "ALL" not in after),
    )


def rights_preview(
    user: ManagedUser,
    groups: Collection[str],
    dropin: str | None,
    *,
    admin: str,
    widen: bool,
) -> tuple[list[str], list[str]]:
    """(what applying *user* changes in its sudo rights, what it leaves narrower than
    stored), for an account that exists. Reads nothing.

    From the machine's state, as the apply decides it (``_apply_privilege``): *groups*
    are the account's groups now, *dropin* its drop-in's text (None when it could not
    be read), *admin* the group a ``full`` or ``nopasswd`` account is added to.
    """
    changes: list[str] = []
    notes: list[str] = []
    tier = user.privilege
    if tier not in ("full", "nopasswd"):
        changes += [f"leaves the {g} group; {ENDS}" for g in um.ADMIN_GROUPS if g in groups]
    elif admin not in groups and widen:
        changes.append(f"joins the {admin} group")
    elif admin not in groups:
        notes.append(
            f"privilege {tier} is stored for it, but it is not in the {admin} group: "
            f"left out (pass --privilege {tier} to put it back)"
        )
    if dropin is None:
        notes.append("sudo rules could not be read without root")
        return changes, notes
    change = dropin_change(user, dropin, widen=widen)
    without = "sudo without a password for"
    if change.gone:
        changes.append(f"sudo rules change: loses {without} {', '.join(change.gone)}; {ENDS}")
    if change.gained:
        changes.append(f"sudo rules change: gains {without} {', '.join(change.gained)}")
    if dropin.strip() and not _sudo_commands(dropin) and change.grant is not None:
        changes.append(
            "sudo rules change: its drop-in, which grants nothing dev-boost can read, is "
            + ("replaced" if change.grant else "removed")
        )
    if "ALL" in change.withheld:
        state = (
            "grants less" if _sudo_commands(dropin)
            else "is gone" if not dropin.strip()
            else "grants nothing dev-boost can read"
        )
        notes.append(
            f"privilege {tier} is stored for it, but its sudoers drop-in {state}: left as "
            f"it is (pass --privilege {tier} to put it back)"
        )
    elif change.withheld:
        flags = " ".join(f"--sudo-cmd {c}" for c in user.sudo_commands)
        notes.append(
            f"{without} {', '.join(change.withheld)} is stored for it, but not in its "
            f"sudoers drop-in: left out (pass {flags} to put it back)"
        )
    return changes, notes


def _apply_privilege(
    ctx: Ctx, user: ManagedUser, uid: int, hold: Callable[[], None], widen: bool = True
) -> list[str]:
    """Set the account's sudo tier; return the rights it had and lost (for the caller
    to act on: they are still held by whatever the account is running). *hold* is
    called before the first of them goes. Without *widen* nothing is given that the
    account does not have now: no admin group is added, and the drop-in only ever gets
    narrower (``dropin_change``)."""
    lost: list[str] = []
    if user.privilege in ("full", "nopasswd"):
        if widen:  # else: in it already, or taken out by its owner and left out
            um.add_admin_group(ctx, user.name)
    else:
        groups = um.remove_admin_group(ctx, user.name, hold=hold)
        lost += [f"the {group} group" for group in groups]
    change = dropin_change(user, um.read_sudoers(ctx, user.name), widen=widen)
    if change.gone:
        hold()
    if change.grant:
        content = um.sudoers_content(f"#{uid}", user.privilege, change.grant)
        assert content is not None  # a grant is only ever for nopasswd or allowlist
        um.write_sudoers(ctx, user.name, content)
    elif change.grant is not None:
        um.remove_sudoers(ctx, user.name)
    if change.gone:
        lost.append("sudo without a password for " + ", ".join(change.gone))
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
    ctx: Ctx,
    user: ManagedUser,
    uid: int,
    drop_groups: tuple[str, ...],
    check_sudo: bool,
    hold: Callable[[], None] = lambda: None,
    widen: bool = True,
) -> list[str]:
    """Take from an account that exists what it must not have; return what it lost.

    The sudo tier and the groups. *hold* is called before the first right goes (an
    account that is already held passes none). When the account should have no sudo,
    and either something was removed or the caller asks (*check_sudo*), sudo itself is
    asked what the account may still run, before anything that can fail.
    """
    lost = _apply_privilege(ctx, user, uid, hold, widen)
    dropped = um.remove_from_groups(ctx, user.name, drop_groups, hold=hold)
    lost += [f"the {group} group" for group in dropped]
    if user.privilege == "none" and (lost or check_sudo):
        report_other_sudo(ctx, user)
    return lost


def _root(ctx: Ctx, *argv: str) -> None:
    res = ctx.ex.run(list(argv), sudo=True)
    if not res.ok:
        raise AccountsError(f"{' '.join(argv)} failed (exit {res.code})")


#: What ``_hold`` writes in the marker of an account it found locked: whether its
#: password was locked, and its expiry date field (``um.lock_state``).
_KEPT = re.compile(r"kept (L|-) (\d+|-)")


def _hold(ctx: Ctx, user: ManagedUser) -> None:
    """Write the marker, then lock an enabled account: the start of the sequence that
    ends its processes.

    The marker is there before the first right is removed and goes only when the whole
    sequence is over (``_release``). A run that fails or is interrupted anywhere in
    between leaves it, and the next apply or enable does the sequence again, whatever
    that one removes. A marker that cannot be written stops the run with nothing
    changed.

    The lock is this sequence's own, and ``_end_processes`` opens it again. So what the
    account's owner had locked before (its password, an expiry date) is written in the
    marker first, and only by the run that makes the marker: a later run would read the
    lock an earlier one took. A marker without it means the account was open.
    """
    marker = kill_marker(user.name)
    found = None if marker.exists() else um.lock_state(ctx, user.name)
    _mark(ctx, user)
    if found is not None and (found[0] or found[1]):
        kept = f"kept {'L' if found[0] else '-'} {found[1] or '-'}\n"
        if not ctx.ex.run(["tee", str(marker)], sudo=True, stdin=kept).ok:
            raise AccountsError(f"could not write {marker}; {user.name} was not changed")
    um.lock(ctx, user.name)


def _kept_lock(ctx: Ctx, user: ManagedUser) -> tuple[bool, str] | None:
    """What ``_hold`` found locked and wrote in the marker: (the password, the expiry
    date field). None when the marker holds none: the account was open."""
    res = ctx.ex.run(["cat", str(kill_marker(user.name))], sudo=True)
    kept = _KEPT.fullmatch(res.stdout.strip()) if res.ok else None
    if kept is None:
        return None
    return kept.group(1) == "L", kept.group(2).strip("-")


def _mark(ctx: Ctx, user: ManagedUser) -> None:
    _root(ctx, "touch", str(kill_marker(user.name)))


def _release(ctx: Ctx, user: ManagedUser) -> None:
    _root(ctx, "rm", "-f", str(kill_marker(user.name)))


def _kill(ctx: Ctx, user: ManagedUser, uid: int) -> None:
    """End what the account runs; the caller has locked it and written the marker."""
    try:
        um.end_processes(ctx, user.name, uid)
    except AccountsError as exc:
        raise AccountsError(
            f"{exc}. {user.name} stays locked and without the rights that were removed; "
            "the next `devboost accounts apply` (or re-run) tries again"
        ) from exc


def _end_processes(ctx: Ctx, user: ManagedUser, uid: int, lost: list[str]) -> None:
    """End what an enabled account runs, with the account already locked and capped.

    A group or a sudo rule that is removed stays in every process the account already
    runs (credentials are read when a process starts). The account is unlocked only
    after a clean kill, and the marker goes last: an unlock that fails is tried again.
    The unlock opens the lock ``_hold`` took, no more: a password or an expiry date
    that was locked before it (``_kept_lock``) is left, or put back, as it was found.
    """
    _kill(ctx, user, uid)
    kept = _kept_lock(ctx, user)
    if kept is None:
        um.unlock(ctx, user.name)
    else:
        um.unlock(ctx, user.name, password=not kept[0], expire=kept[1])
        if kept[1]:
            log.warn(
                f"{user.name}: it had an expiry date before this run (day {kept[1]} "
                "since 1970), which was put back: an account its owner locked is not "
                "opened here"
            )
    _release(ctx, user)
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
    widen: bool = True,
) -> None:
    """Converge *user*. Root's part first, then what runs as the account.

    The account may be hostile and owns its home: it can make any command that runs as
    it fail or hang. So everything root enforces on it (lock, privilege, caps, quota,
    linger) is applied before the first such command, and a re-apply can always tighten
    the account. The key write raises ``AccountsError`` when the account blocks it.

    When a right is about to be removed, or an earlier sequence did not finish
    (``kill_marker``), the account is held (``_hold``: marker, lock) before anything is
    taken from it, and its processes are ended. Before that kill it is locked, without
    the rights and capped, so a kill that fails leaves it that way (``_end_processes``).
    When a step in between fails, the kill is still tried and the step's error is raised
    afterwards; the account stays locked and marked, and the next apply does it again.

    *drop_groups* are groups the account must not be in (a runner without container
    access: ``docker``). A disabled account is locked first, then tightened the same
    way, and its processes are ended whatever the tightening did (``disable_user``).
    *check_sudo* has the account's remaining sudo rights checked and reported even when
    nothing was removed (a create, an adoption, every `runner` run).
    Without *widen* (a `runner` run on an account that exists, with no sudo flag typed)
    the account's sudo rights are only ever narrowed: what is stored for it but not on
    the machine is not put back (``dropin_change``).
    """
    if not user.enabled:
        def tighten(uid: int) -> None:
            _tighten(ctx, user, uid, drop_groups, check_sudo, widen=widen)
            um.set_slice(ctx, uid, ram=user.ram, cpu=user.cpu, tasks=user.tasks)

        disable_user(ctx, user, tighten=tighten)
        return
    home = home_of(user)
    shell = "/usr/sbin/nologin" if user.lock_shell else user.shell
    pending = kill_marker(user.name).exists()
    if pending and not um.exists(ctx, user.name):
        # A delete removed the account and not all that was set for its uid: that is
        # finished before the name is made again, or the uid's record would be lost.
        try:
            _finish_delete(ctx, user)
        except AccountsError as exc:
            raise AccountsError(
                f"{exc}. {user.name} is not made again until what an earlier delete left "
                "is removed; running this again tries again"
            ) from exc
        pending = False
    if user.disk is not None and um.fstype_of(ctx, "/home") == "btrfs":
        um.ensure_subvolume(ctx, home)
        um.ensure_user(ctx, user.name, shell=shell, home=home)
    else:
        um.ensure_user(ctx, user.name, shell=shell)
    uid = um.uid_of(ctx, user.name)
    held = False

    def hold() -> None:
        nonlocal held
        if not held:
            _hold(ctx, user)
            held = True

    if pending:
        hold()
    tightened = False
    try:
        lost = _tighten(ctx, user, uid, drop_groups, check_sudo, hold, widen)
        um.set_slice(ctx, uid, ram=user.ram, cpu=user.cpu, tasks=user.tasks)
        tightened = True
    finally:
        if held and not tightened:
            # Like a disable: the kill does not wait for a run in which every step
            # works. The account stays locked and the marker stays, for the next apply.
            _kill(ctx, user, uid)
    if held:
        _end_processes(ctx, user, uid, lost)
    if user.disk is not None:
        status = um.set_quota(ctx, user.name, home, user.disk)
        (log.ok if status == "enforced" else log.warn)(f"{user.name}: disk quota {status}")
    (um.enable_linger if user.linger else um.disable_linger)(ctx, user.name)
    # Root's part is done. From here on commands run as the account.
    um.set_authorized_keys(ctx, user.name, user.ssh_authorized_keys)
    if bootstrap is not None and user.bootstrap_profiles:
        bootstrap(ctx, user)


def disable_user(
    ctx: Ctx, user: ManagedUser, *, tighten: Callable[[int], None] | None = None
) -> None:
    """Lock the account and leave none of its processes running.

    Locked first, before anything that can fail, so nothing new can log in while the
    rest is ended; then the marker (``_mark``), so a disable that does not finish is
    finished by the next apply or enable. Linger is turned off: a lingering user's
    manager is started again at boot, with the account's own units. ``enable``
    re-applies the account, which turns linger back on.

    *tighten* (``apply_user``: the rights and the caps) runs on the locked account,
    before the kill, so a kill that fails leaves it without them. The kill is tried even
    when *tighten* fails; its error is raised afterwards.
    """
    if not um.exists(ctx, user.name):
        return
    um.lock(ctx, user.name)
    _mark(ctx, user)
    um.disable_linger(ctx, user.name)
    uid = um.uid_of(ctx, user.name)
    try:
        if tighten is not None:
            tighten(uid)
    finally:
        _kill(ctx, user, uid)
    _release(ctx, user)


def enable_user(ctx: Ctx, user: ManagedUser) -> None:
    """Unlock and re-apply. With a kill still pending (a disable or an apply whose kill
    did not finish) the account stays locked until ``apply_user`` has ended its
    processes; it is unlocked there, after the proof."""
    marker = kill_marker(user.name)
    if not marker.exists():
        um.unlock(ctx, user.name)
    elif _kept_lock(ctx, user) is not None:
        # Enabling is the owner asking for it open: the lock a hold found is not kept.
        if not ctx.ex.run(["tee", str(marker)], sudo=True, stdin="").ok:
            raise AccountsError(f"could not write {marker}; {user.name} was not enabled")
    apply_user(ctx, user)


def _left_uid(ctx: Ctx, name: str) -> int | None:
    """The uid ``delete_user`` wrote in *name*'s marker, None when it holds none.

    Read by root, as it is written (`sudo tee`, under root's umask): the caller may be
    an admin who cannot open it. A marker that is there and cannot be read, or holds
    something else, raises: it is never taken for "no uid", which would end the
    clean-up with nothing removed.
    """
    marker = kill_marker(name)
    if not marker.exists():
        return None
    res = ctx.ex.run(["cat", str(marker)], sudo=True)
    text = res.stdout.strip()
    if res.ok and _KEPT.fullmatch(text):
        return None  # a hold's own note (``_hold``), not a delete's uid
    if not res.ok or (text and not text.isdigit()):
        raise AccountsError(
            f"could not read the uid in {marker} (cat exit {res.code}); nothing was "
            f"removed for {name}"
        )
    return int(text) if text else None


def delete_user(ctx: Ctx, user: ManagedUser, *, purge: bool = False) -> None:
    """Remove the account and what was set for its uid. Any failure raises, and the
    caller keeps the account in the registry; running it again finishes the job.
    ``userdel`` exiting non-zero with the account gone (it could not remove the home)
    does not stop the clean-up: it is raised at the end, for the operator to see.

    The account is held first, as in ``apply_user``: the marker, then the lock, before
    the first right goes, so a delete that stops at the kill is finished by the next
    apply or enable (kill, then unlock) and never by an unlock alone. Then what gives
    the account rights goes (the sudoers drop-in, the admin groups): a delete that
    stops half-way must never leave it with more than it had. Until
    ``userdel`` has succeeded the account is locked, without those rights, and under
    whatever caps the last apply set: what holds it down (the caps, the quota) goes
    last, once the account is really gone, so a surviving process is never left
    uncapped. Its other groups (``docker``) go with ``userdel``: a process keeps the
    groups it started with until it is killed, whenever the membership is removed.

    The marker holds the uid: after ``userdel`` no name leads to it, and a clean-up
    that failed could not be run again. Everything of the clean-up is tried; the marker
    goes last, and only when nothing failed. Left on an account ``userdel`` did not
    remove (it failed, or the run was interrupted), it is an ordinary pending kill: the
    next apply ends the processes and unlocks an enabled account. Left for a uid whose
    name is gone, it is finished by the next delete, or by ``apply_user`` before it
    makes the name again (``_finish_delete``).
    """
    marker = str(kill_marker(user.name))
    if not um.exists(ctx, user.name):
        um.remove_sudoers(ctx, user.name)
        _finish_delete(ctx, user, purge=purge)
        return
    uid = um.uid_of(ctx, user.name)
    if not ctx.ex.run(["tee", marker], sudo=True, stdin=f"{uid}\n").ok:
        raise AccountsError(f"could not write {marker}; {user.name} was not removed")
    um.lock(ctx, user.name)
    um.remove_sudoers(ctx, user.name)
    um.remove_admin_group(ctx, user.name)
    um.disable_linger(ctx, user.name)
    um.end_processes(ctx, user.name, uid)
    complaint = um.delete(ctx, user.name)
    try:
        _clear_uid(ctx, user, uid, purge=purge)
    except AccountsError as exc:
        if complaint is None:
            raise
        raise AccountsError(f"{exc}. Also: {complaint}") from exc
    _release(ctx, user)
    if complaint is not None:
        # The account is gone, so the clean-up was done all the same; what userdel
        # could not remove (the home, the mail spool) is the operator's to look at.
        raise AccountsError(
            f"{user.name} is gone and nothing set for its uid {uid} is left, but "
            f"{complaint} — remove what it could not (files of uid {uid}) by hand"
        )


def _clear_uid(ctx: Ctx, user: ManagedUser, uid: int, *, purge: bool) -> None:
    """Remove what was set for *uid*, which *user* had and no account has now: the caps,
    the quota and, with *purge*, its files. Everything is tried; a revert that failed
    raises afterwards."""
    failed: AccountsError | None = None
    um.clear_slice(ctx, uid)
    try:
        um.revert_slice(ctx, uid)
    except AccountsError as exc:
        failed = exc
    if user.disk is not None:
        # By uid: the name is gone, and the uid may be handed to the next account.
        um.clear_quota(ctx, str(uid), home_of(user))
    if purge:
        ctx.ex.run(["find", "/", "-xdev", "-uid", str(uid), "-delete"], sudo=True)
    if failed is not None:
        raise AccountsError(
            f"{user.name} is gone, but what was set for its uid {uid} is not all removed "
            f"({failed}); run `devboost accounts delete {user.name}` again"
        )


def _finish_delete(ctx: Ctx, user: ManagedUser, *, purge: bool = False) -> None:
    """With the name gone: finish the clean-up for the uid an earlier delete left in the
    marker, then remove the marker. Raises, and keeps the marker, when it cannot."""
    left = _left_uid(ctx, user.name)
    if left is not None and ctx.ex.run(["getent", "passwd", str(left)]).ok:
        log.warn(
            f"{user.name}: its uid {left} now belongs to another account, so nothing "
            f"set for that uid was removed — check `systemctl cat user-{left}.slice`"
        )
    elif left is not None:
        _clear_uid(ctx, user, left, purge=purge)
    _release(ctx, user)


def save(ctx: Ctx, users: Mapping[str, ManagedUser]) -> None:
    path = users_path()
    ctx.ex.run(["install", "-d", "-m", "755", str(path.parent)], sudo=True)
    ctx.ex.run(["tee", str(path)], sudo=True, stdin=dump_users_toml(users))
